from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg
import discord
from discord import app_commands
from discord.ext import commands

from config import KURULUM_PANEL_IMAGE_URL


def _normalize_image_url(url: str) -> str:
	normalized = (url or "").strip()
	if not normalized:
		return ""
	if "cdn.discordapp.com/attachments/" in normalized:
		return normalized.split("?", 1)[0]
	return normalized


class ModerationRepository:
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
			raise RuntimeError("Moderasyon veritabani baglantisi kurulamadi")
		return self._pool

	async def _ensure_schema(self) -> None:
		pool = await self._require_pool()
		await pool.execute(
			"""
			CREATE TABLE IF NOT EXISTS moderation_settings (
				guild_id BIGINT PRIMARY KEY,
				authority_role_id BIGINT,
				muted_role_id BIGINT,
				log_channel_id BIGINT,
				enabled BOOLEAN NOT NULL DEFAULT FALSE,
				updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
			)
			"""
		)
		await pool.execute(
			"""
			CREATE TABLE IF NOT EXISTS moderation_cases (
				id BIGSERIAL PRIMARY KEY,
				guild_id BIGINT NOT NULL,
				user_id BIGINT NOT NULL,
				moderator_id BIGINT NOT NULL,
				action_type TEXT NOT NULL,
				reason TEXT NOT NULL,
				created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
			)
			"""
		)
		await pool.execute(
			"""
			CREATE INDEX IF NOT EXISTS idx_moderation_cases_guild_user_created
			ON moderation_cases (guild_id, user_id, created_at DESC)
			"""
		)
		await pool.execute(
			"""
			CREATE TABLE IF NOT EXISTS moderation_mute_states (
				guild_id BIGINT NOT NULL,
				user_id BIGINT NOT NULL,
				stored_role_ids BIGINT[] NOT NULL DEFAULT '{}',
				unmute_at TIMESTAMPTZ,
				moderator_id BIGINT,
				reason TEXT,
				updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
				PRIMARY KEY (guild_id, user_id)
			)
			"""
		)
		await pool.execute(
			"""
			CREATE INDEX IF NOT EXISTS idx_moderation_mute_states_unmute_at
			ON moderation_mute_states (unmute_at)
			"""
		)

	async def get_settings(self, guild_id: int) -> dict[str, Any]:
		pool = await self._require_pool()
		row = await pool.fetchrow(
			"""
			SELECT authority_role_id, muted_role_id, log_channel_id, enabled
			FROM moderation_settings
			WHERE guild_id = $1
			""",
			guild_id,
		)
		if row is None:
			return {
				"authority_role_id": None,
				"muted_role_id": None,
				"log_channel_id": None,
				"enabled": False,
			}
		return {
			"authority_role_id": int(row["authority_role_id"]) if row["authority_role_id"] else None,
			"muted_role_id": int(row["muted_role_id"]) if row["muted_role_id"] else None,
			"log_channel_id": int(row["log_channel_id"]) if row["log_channel_id"] else None,
			"enabled": bool(row["enabled"]),
		}

	async def upsert_settings(
		self,
		guild_id: int,
		*,
		authority_role_id: int | None = None,
		muted_role_id: int | None = None,
		log_channel_id: int | None = None,
		enabled: bool | None = None,
	) -> None:
		current = await self.get_settings(guild_id)
		new_authority = authority_role_id if authority_role_id is not None else current["authority_role_id"]
		new_muted = muted_role_id if muted_role_id is not None else current["muted_role_id"]
		new_log = log_channel_id if log_channel_id is not None else current["log_channel_id"]
		new_enabled = enabled if enabled is not None else current["enabled"]

		pool = await self._require_pool()
		await pool.execute(
			"""
			INSERT INTO moderation_settings (
				guild_id, authority_role_id, muted_role_id, log_channel_id, enabled, updated_at
			)
			VALUES ($1, $2, $3, $4, $5, NOW())
			ON CONFLICT (guild_id)
			DO UPDATE SET
				authority_role_id = EXCLUDED.authority_role_id,
				muted_role_id = EXCLUDED.muted_role_id,
				log_channel_id = EXCLUDED.log_channel_id,
				enabled = EXCLUDED.enabled,
				updated_at = NOW()
			""",
			guild_id,
			new_authority,
			new_muted,
			new_log,
			new_enabled,
		)

	async def close(self) -> None:
		if self._pool is not None:
			await self._pool.close()
			self._pool = None

	async def create_case(
		self,
		guild_id: int,
		*,
		user_id: int,
		moderator_id: int,
		action_type: str,
		reason: str,
	) -> dict[str, Any]:
		pool = await self._require_pool()
		row = await pool.fetchrow(
			"""
			INSERT INTO moderation_cases (
				guild_id, user_id, moderator_id, action_type, reason
			)
			VALUES ($1, $2, $3, $4, $5)
			RETURNING id, guild_id, user_id, moderator_id, action_type, reason, created_at
			""",
			guild_id,
			user_id,
			moderator_id,
			action_type,
			reason,
		)
		if row is None:
			raise RuntimeError("Ceza kaydi olusturulamadi")

		return {
			"id": int(row["id"]),
			"guild_id": int(row["guild_id"]),
			"user_id": int(row["user_id"]),
			"moderator_id": int(row["moderator_id"]),
			"action_type": str(row["action_type"]),
			"reason": str(row["reason"]),
			"created_at": row["created_at"],
		}

	async def get_recent_cases(
		self,
		guild_id: int,
		*,
		user_id: int | None = None,
		limit: int = 10,
	) -> list[dict[str, Any]]:
		pool = await self._require_pool()
		if user_id is None:
			rows = await pool.fetch(
				"""
				SELECT id, guild_id, user_id, moderator_id, action_type, reason, created_at
				FROM moderation_cases
				WHERE guild_id = $1
				ORDER BY created_at DESC
				LIMIT $2
				""",
				guild_id,
				limit,
			)
		else:
			rows = await pool.fetch(
				"""
				SELECT id, guild_id, user_id, moderator_id, action_type, reason, created_at
				FROM moderation_cases
				WHERE guild_id = $1 AND user_id = $2
				ORDER BY created_at DESC
				LIMIT $3
				""",
				guild_id,
				user_id,
				limit,
			)

		cases: list[dict[str, Any]] = []
		for row in rows:
			cases.append(
				{
					"id": int(row["id"]),
					"guild_id": int(row["guild_id"]),
					"user_id": int(row["user_id"]),
					"moderator_id": int(row["moderator_id"]),
					"action_type": str(row["action_type"]),
					"reason": str(row["reason"]),
					"created_at": row["created_at"],
				}
			)
		return cases

	async def get_case_count(self, guild_id: int) -> int:
		pool = await self._require_pool()
		count = await pool.fetchval(
			"SELECT COUNT(*) FROM moderation_cases WHERE guild_id = $1",
			guild_id,
		)
		return int(count or 0)

	async def get_user_cases(self, guild_id: int, user_id: int, *, limit: int = 25) -> list[dict[str, Any]]:
		pool = await self._require_pool()
		rows = await pool.fetch(
			"""
			SELECT id, guild_id, user_id, moderator_id, action_type, reason, created_at
			FROM moderation_cases
			WHERE guild_id = $1 AND user_id = $2
			ORDER BY created_at DESC
			LIMIT $3
			""",
			guild_id,
			user_id,
			limit,
		)

		result: list[dict[str, Any]] = []
		for row in rows:
			result.append(
				{
					"id": int(row["id"]),
					"guild_id": int(row["guild_id"]),
					"user_id": int(row["user_id"]),
					"moderator_id": int(row["moderator_id"]),
					"action_type": str(row["action_type"]),
					"reason": str(row["reason"]),
					"created_at": row["created_at"],
				}
			)
		return result

	async def get_user_warnings(self, guild_id: int, user_id: int, *, limit: int = 25) -> list[dict[str, Any]]:
		pool = await self._require_pool()
		rows = await pool.fetch(
			"""
			SELECT id, guild_id, user_id, moderator_id, action_type, reason, created_at
			FROM moderation_cases
			WHERE guild_id = $1 AND user_id = $2 AND action_type = 'warn'
			ORDER BY created_at DESC
			LIMIT $3
			""",
			guild_id,
			user_id,
			limit,
		)

		result: list[dict[str, Any]] = []
		for row in rows:
			result.append(
				{
					"id": int(row["id"]),
					"guild_id": int(row["guild_id"]),
					"user_id": int(row["user_id"]),
					"moderator_id": int(row["moderator_id"]),
					"action_type": str(row["action_type"]),
					"reason": str(row["reason"]),
					"created_at": row["created_at"],
				}
			)
		return result

	async def get_case_by_id(self, guild_id: int, case_id: int) -> dict[str, Any] | None:
		pool = await self._require_pool()
		row = await pool.fetchrow(
			"""
			SELECT id, guild_id, user_id, moderator_id, action_type, reason, created_at
			FROM moderation_cases
			WHERE guild_id = $1 AND id = $2
			""",
			guild_id,
			case_id,
		)
		if row is None:
			return None

		return {
			"id": int(row["id"]),
			"guild_id": int(row["guild_id"]),
			"user_id": int(row["user_id"]),
			"moderator_id": int(row["moderator_id"]),
			"action_type": str(row["action_type"]),
			"reason": str(row["reason"]),
			"created_at": row["created_at"],
		}

	async def delete_case_by_id(self, guild_id: int, case_id: int) -> bool:
		pool = await self._require_pool()
		result = await pool.execute(
			"DELETE FROM moderation_cases WHERE guild_id = $1 AND id = $2",
			guild_id,
			case_id,
		)
		return result.endswith("1")

	async def upsert_mute_state(
		self,
		guild_id: int,
		user_id: int,
		*,
		stored_role_ids: list[int],
		unmute_at: datetime | None,
		moderator_id: int | None,
		reason: str | None,
	) -> None:
		pool = await self._require_pool()
		await pool.execute(
			"""
			INSERT INTO moderation_mute_states (
				guild_id, user_id, stored_role_ids, unmute_at, moderator_id, reason, updated_at
			)
			VALUES ($1, $2, $3::BIGINT[], $4, $5, $6, NOW())
			ON CONFLICT (guild_id, user_id)
			DO UPDATE SET
				stored_role_ids = EXCLUDED.stored_role_ids,
				unmute_at = EXCLUDED.unmute_at,
				moderator_id = EXCLUDED.moderator_id,
				reason = EXCLUDED.reason,
				updated_at = NOW()
			""",
			guild_id,
			user_id,
			stored_role_ids,
			unmute_at,
			moderator_id,
			reason,
		)

	async def get_mute_state(self, guild_id: int, user_id: int) -> dict[str, Any] | None:
		pool = await self._require_pool()
		row = await pool.fetchrow(
			"""
			SELECT guild_id, user_id, stored_role_ids, unmute_at, moderator_id, reason
			FROM moderation_mute_states
			WHERE guild_id = $1 AND user_id = $2
			""",
			guild_id,
			user_id,
		)
		if row is None:
			return None

		stored_role_ids_raw = row["stored_role_ids"] or []
		return {
			"guild_id": int(row["guild_id"]),
			"user_id": int(row["user_id"]),
			"stored_role_ids": [int(role_id) for role_id in stored_role_ids_raw],
			"unmute_at": row["unmute_at"],
			"moderator_id": int(row["moderator_id"]) if row["moderator_id"] else None,
			"reason": row["reason"],
		}

	async def delete_mute_state(self, guild_id: int, user_id: int) -> None:
		pool = await self._require_pool()
		await pool.execute(
			"DELETE FROM moderation_mute_states WHERE guild_id = $1 AND user_id = $2",
			guild_id,
			user_id,
		)

	async def get_expired_mute_states(self, now_utc: datetime) -> list[dict[str, Any]]:
		pool = await self._require_pool()
		rows = await pool.fetch(
			"""
			SELECT guild_id, user_id, stored_role_ids, unmute_at, moderator_id, reason
			FROM moderation_mute_states
			WHERE unmute_at IS NOT NULL AND unmute_at <= $1
			""",
			now_utc,
		)

		states: list[dict[str, Any]] = []
		for row in rows:
			stored_role_ids_raw = row["stored_role_ids"] or []
			states.append(
				{
					"guild_id": int(row["guild_id"]),
					"user_id": int(row["user_id"]),
					"stored_role_ids": [int(role_id) for role_id in stored_role_ids_raw],
					"unmute_at": row["unmute_at"],
					"moderator_id": int(row["moderator_id"]) if row["moderator_id"] else None,
					"reason": row["reason"],
				}
			)
		return states


class ModerationChannelPickerView(discord.ui.View):
	def __init__(self, cog: "YetkiliMod", guild: discord.Guild) -> None:
		super().__init__(timeout=120)
		self.cog = cog
		self.guild = guild

	@discord.ui.select(
		cls=discord.ui.ChannelSelect,
		placeholder="Log kanali sec",
		channel_types=[discord.ChannelType.text],
		min_values=1,
		max_values=1,
	)
	async def pick_log_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect) -> None:
		channel = select.values[0]
		channel_id = getattr(channel, "id", None)
		if channel_id is None:
			await interaction.response.send_message("Kanal bilgisi okunamadi.", ephemeral=True)
			return

		await self.cog.repo.upsert_settings(self.guild.id, log_channel_id=int(channel_id))
		mention = getattr(channel, "mention", f"<#{channel_id}>")
		await interaction.response.send_message(
			f"Moderasyon log kanali {mention} olarak kaydedildi.",
			ephemeral=True,
		)
		self.stop()


class ModerationRoleSelect(discord.ui.Select):
	def __init__(self, parent_view: "ModerationRolePickerView") -> None:
		self.parent_view = parent_view
		super().__init__(placeholder="Rol sec", min_values=1, max_values=1, options=[])

	async def callback(self, interaction: discord.Interaction) -> None:
		if interaction.user.id != self.parent_view.owner_id:
			await interaction.response.send_message("Bu paneli sadece acan yetkili kullanabilir.", ephemeral=True)
			return

		selected_role_id = int(self.values[0])
		if selected_role_id == 0:
			await interaction.response.send_message("Secilebilir rol bulunamadi.", ephemeral=True)
			return

		role = self.parent_view.guild.get_role(selected_role_id)
		if role is None:
			await interaction.response.send_message("Rol bulunamadi, tekrar deneyin.", ephemeral=True)
			return

		if self.parent_view.role_type == "authority":
			await self.parent_view.cog.repo.upsert_settings(self.parent_view.guild.id, authority_role_id=role.id)
			await interaction.response.send_message(f"Yetkili rol {role.mention} olarak kaydedildi.", ephemeral=True)
		else:
			await self.parent_view.cog.repo.upsert_settings(self.parent_view.guild.id, muted_role_id=role.id)
			await interaction.response.send_message(f"Susturma rolu {role.mention} olarak kaydedildi.", ephemeral=True)

		self.parent_view.stop()


class ModerationRolePickerView(discord.ui.View):
	def __init__(self, cog: "YetkiliMod", guild: discord.Guild, role_type: str, owner_id: int) -> None:
		super().__init__(timeout=180)
		self.cog = cog
		self.guild = guild
		self.role_type = role_type
		self.owner_id = owner_id
		self.page = 0
		self.page_size = 25
		self.roles = [
			role
			for role in sorted(guild.roles, key=lambda current_role: current_role.position, reverse=True)
			if role != guild.default_role
		]

		self.role_select = ModerationRoleSelect(self)
		self.add_item(self.role_select)
		self._refresh_components()

	def _max_page(self) -> int:
		if not self.roles:
			return 0
		return (len(self.roles) - 1) // self.page_size

	def _current_page_roles(self) -> list[discord.Role]:
		start = self.page * self.page_size
		end = start + self.page_size
		return self.roles[start:end]

	def _refresh_components(self) -> None:
		page_roles = self._current_page_roles()
		if not page_roles:
			self.role_select.options = [
				discord.SelectOption(label="Rol bulunamadi", value="0", description="Bu sunucuda secilebilir rol yok"),
			]
			self.role_select.disabled = True
		else:
			options: list[discord.SelectOption] = []
			for role in page_roles:
				options.append(
					discord.SelectOption(
						label=role.name[:100],
						value=str(role.id),
						description=f"Rol ID: {role.id}"[:100],
					)
				)
			self.role_select.options = options
			self.role_select.disabled = False

		total_pages = self._max_page() + 1
		self.role_select.placeholder = f"Rol sec ({self.page + 1}/{total_pages})"
		self.previous_page.disabled = self.page <= 0
		self.next_page.disabled = self.page >= self._max_page()

	@discord.ui.button(label="◀", style=discord.ButtonStyle.secondary, row=1)
	async def previous_page(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
		if interaction.user.id != self.owner_id:
			await interaction.response.send_message("Bu paneli sadece acan yetkili kullanabilir.", ephemeral=True)
			return

		self.page = max(0, self.page - 1)
		self._refresh_components()
		await interaction.response.edit_message(view=self)

	@discord.ui.button(label="▶", style=discord.ButtonStyle.secondary, row=1)
	async def next_page(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
		if interaction.user.id != self.owner_id:
			await interaction.response.send_message("Bu paneli sadece acan yetkili kullanabilir.", ephemeral=True)
			return

		self.page = min(self._max_page(), self.page + 1)
		self._refresh_components()
		await interaction.response.edit_message(view=self)


class ModerationSetupView(discord.ui.View):
	def __init__(self, cog: "YetkiliMod", guild: discord.Guild, owner_id: int) -> None:
		super().__init__(timeout=300)
		self.cog = cog
		self.guild = guild
		self.owner_id = owner_id

	async def interaction_check(self, interaction: discord.Interaction) -> bool:
		if interaction.user.id != self.owner_id:
			await interaction.response.send_message(
				"Bu paneli sadece acan yetkili kullanabilir.",
				ephemeral=True,
			)
			return False
		return True

	@discord.ui.button(label="📁 Log Kanal Sec", style=discord.ButtonStyle.primary)
	async def set_log_channel(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
		await interaction.response.send_message(
			"Moderasyon log mesaji icin metin kanali sec.",
			view=ModerationChannelPickerView(self.cog, self.guild),
			ephemeral=True,
		)

	@discord.ui.button(label="🔇 Susturma Rolu Sec", style=discord.ButtonStyle.secondary)
	async def set_muted_role(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
		await interaction.response.send_message(
			"Susturma/izolasyon icin kullanilacak rolu sec.",
			view=ModerationRolePickerView(self.cog, self.guild, "muted", self.owner_id),
			ephemeral=True,
		)

	@discord.ui.button(label="✅ Sistemi Aktif Et", style=discord.ButtonStyle.success)
	async def enable_system(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
		settings = await self.cog.repo.get_settings(self.guild.id)
		if settings["log_channel_id"] is None:
			await interaction.response.send_message(
				"Aktif etmek icin log kanalini ayarla.",
				ephemeral=True,
			)
			return

		await self.cog.repo.upsert_settings(self.guild.id, enabled=True)
		embed = await self.cog.build_setup_embed(self.guild)
		await interaction.response.edit_message(embed=embed, view=self)

	@discord.ui.button(label="⛔ Sistemi Kapat", style=discord.ButtonStyle.danger)
	async def disable_system(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
		await self.cog.repo.upsert_settings(self.guild.id, enabled=False)
		embed = await self.cog.build_setup_embed(self.guild)
		await interaction.response.edit_message(embed=embed, view=self)

	@discord.ui.button(label="🔄 Yenile", style=discord.ButtonStyle.secondary)
	async def refresh_panel(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
		embed = await self.cog.build_setup_embed(self.guild)
		await interaction.response.edit_message(embed=embed, view=self)


class YetkiliMod(commands.Cog):
	def __init__(self, bot: commands.Bot, dsn: str) -> None:
		self.bot = bot
		self.repo = ModerationRepository(dsn)
		self._duration_re = re.compile(r"^(\d+)([smhd])$", re.IGNORECASE)
		self._mute_watcher_task: asyncio.Task | None = None
		self._action_labels: dict[str, str] = {
			"warn": "Uyari Verme",
			"mute_role": "Susturma Rolu Ile Susturma",
			"timeout": "Zaman Asimina Alma",
			"unmute": "Susturma Rolunu Kaldirma",
			"unmute_auto": "Otomatik Susturma Kaldirma",
			"untimeout": "Zaman Asimini Kaldirma",
			"kick": "Sunucudan Atma",
			"ban": "Sunucudan Yasaklama",
			"unban": "Yasagi Kaldirma",
			"unauthorized_attempt": "Yetkisiz Yetkili Komut Denemesi",
		}

	async def cog_unload(self) -> None:
		if self._mute_watcher_task is not None:
			self._mute_watcher_task.cancel()
			self._mute_watcher_task = None
		await self.repo.close()

	def _is_authorized(self, member: discord.Member) -> bool:
		permissions = member.guild_permissions
		return permissions.ban_members or permissions.administrator

	def _can_use_moderation(self, member: discord.Member, settings: dict[str, Any]) -> bool:
		_ = settings
		return self._is_authorized(member)

	def _has_role(self, member: discord.Member, role_id: int | None) -> bool:
		if role_id is None:
			return False
		return any(role.id == int(role_id) for role in member.roles)

	def _is_target_higher_or_equal(self, actor: discord.Member, target: discord.Member) -> bool:
		if actor.guild.owner_id == actor.id:
			return False
		return target.top_role >= actor.top_role

	def _can_punish_target(
		self,
		*,
		guild: discord.Guild,
		actor: discord.Member,
		target: discord.Member,
		settings: dict[str, Any],
		action: str,
	) -> tuple[bool, str | None]:
		if target.id == guild.owner_id:
			return False, "Sunucu sahibine islem uygulayamazsin."

		if target.id == actor.id:
			return False, "Kendine bu islemi uygulayamazsin."

		if self._is_target_higher_or_equal(actor, target):
			return False, "Hiyerarsi nedeniyle bu kullaniciya islem uygulayamazsin."

		if guild.me is not None and target.top_role >= guild.me.top_role:
			return False, "Bot hiyerarsi nedeniyle bu kullaniciya islem uygulayamiyor."

		target_perms = target.guild_permissions
		if action in {"ban", "timeout", "kick", "mute_role"} and (target_perms.administrator or target_perms.ban_members):
			return False, "Ban veya yonetici yetkisi olan kullaniciya bu islem uygulanamaz."

		authority_role_id = settings.get("authority_role_id")
		if action == "ban" and self._has_role(target, authority_role_id) and target_perms.ban_members:
			return False, "Yetkili rolu ve ban yetkisi olan kullanici yasaklanamaz."

		return True, None

	def _now_utc(self) -> datetime:
		return datetime.now(timezone.utc)

	def _extract_removable_roles(self, member: discord.Member, muted_role: discord.Role) -> list[discord.Role]:
		bot_member = member.guild.me
		if bot_member is None:
			return []

		roles: list[discord.Role] = []
		for role in member.roles:
			if role == member.guild.default_role or role == muted_role:
				continue
			if role.managed:
				continue
			if role >= bot_member.top_role:
				continue
			roles.append(role)
		return roles

	async def _ensure_muted_role_channel_permissions(self, guild: discord.Guild, muted_role: discord.Role) -> None:
		for channel in guild.channels:
			try:
				overwrite = channel.overwrites_for(muted_role)
				changed = False

				if isinstance(channel, (discord.TextChannel, discord.CategoryChannel, discord.ForumChannel)):
					if overwrite.view_channel is not True:
						overwrite.view_channel = True
						changed = True
					if overwrite.send_messages is not False:
						overwrite.send_messages = False
						changed = True
					if overwrite.send_messages_in_threads is not False:
						overwrite.send_messages_in_threads = False
						changed = True
					if overwrite.add_reactions is not False:
						overwrite.add_reactions = False
						changed = True
					if isinstance(channel, discord.ForumChannel):
						if overwrite.create_public_threads is not False:
							overwrite.create_public_threads = False
							changed = True
						if overwrite.create_private_threads is not False:
							overwrite.create_private_threads = False
							changed = True

				if isinstance(channel, discord.VoiceChannel):
					if overwrite.view_channel is not True:
						overwrite.view_channel = True
						changed = True
					if overwrite.connect is not False:
						overwrite.connect = False
						changed = True
					if overwrite.speak is not False:
						overwrite.speak = False
						changed = True

				if changed:
					await channel.set_permissions(muted_role, overwrite=overwrite, reason="Susturma rolu kanal izin guncellemesi")
			except discord.Forbidden:
				continue
			except discord.HTTPException:
				continue

	async def _restore_member_roles_from_state(self, guild: discord.Guild, member: discord.Member) -> None:
		state = await self.repo.get_mute_state(guild.id, member.id)
		if state is None:
			return

		bot_member = guild.me
		if bot_member is None:
			return

		roles_to_add: list[discord.Role] = []
		for role_id in state["stored_role_ids"]:
			role = guild.get_role(int(role_id))
			if role is None:
				continue
			if role.managed:
				continue
			if role >= bot_member.top_role:
				continue
			roles_to_add.append(role)

		if roles_to_add:
			await member.add_roles(*roles_to_add, reason="Susturma kaldirildi, eski roller geri yuklendi")

	async def _remove_muted_role_and_restore(
		self,
		*,
		guild: discord.Guild,
		member: discord.Member,
		reason: str,
		moderator_id: int | None,
		action_type: str,
	) -> None:
		settings = await self.repo.get_settings(guild.id)
		muted_role_id = settings.get("muted_role_id")
		muted_role = guild.get_role(int(muted_role_id)) if muted_role_id else None

		if muted_role is not None and muted_role in member.roles:
			await member.remove_roles(muted_role, reason=reason)

		await self._restore_member_roles_from_state(guild, member)
		await self.repo.delete_mute_state(guild.id, member.id)

		moderator = moderator_id if moderator_id is not None else (self.bot.user.id if self.bot.user else guild.owner_id)
		case = await self.repo.create_case(
			guild.id,
			user_id=member.id,
			moderator_id=int(moderator),
			action_type=action_type,
			reason=reason,
		)
		await self._send_case_log(guild, case)

	def _start_mute_watcher(self) -> None:
		if self._mute_watcher_task is not None and not self._mute_watcher_task.done():
			return
		self._mute_watcher_task = asyncio.create_task(self._mute_watcher_loop())

	async def _mute_watcher_loop(self) -> None:
		await self.bot.wait_until_ready()
		while not self.bot.is_closed():
			try:
				expired_states = await self.repo.get_expired_mute_states(self._now_utc())
				for state in expired_states:
					guild = self.bot.get_guild(int(state["guild_id"]))
					if guild is None:
						await self.repo.delete_mute_state(int(state["guild_id"]), int(state["user_id"]))
						continue

					member = guild.get_member(int(state["user_id"]))
					if member is None:
						try:
							member = await guild.fetch_member(int(state["user_id"]))
						except (discord.NotFound, discord.Forbidden, discord.HTTPException):
							await self.repo.delete_mute_state(guild.id, int(state["user_id"]))
							continue

					try:
						await self._remove_muted_role_and_restore(
							guild=guild,
							member=member,
							reason="Susturma suresi doldu",
							moderator_id=None,
							action_type="unmute_auto",
						)
					except discord.Forbidden:
						continue
					except discord.HTTPException:
						continue
			except Exception:
				pass

			await asyncio.sleep(20)

	def _extract_duration_from_reason(self, reason: str) -> str | None:
		match = re.search(r"\|\s*sure\s*=\s*([^|]+)", reason or "", flags=re.IGNORECASE)
		if not match:
			return None
		duration_text = match.group(1).strip()
		if not duration_text:
			return None
		return self._format_duration_for_display(duration_text)

	def _format_duration_for_display(self, raw_duration: str) -> str:
		parsed = self._parse_sure(raw_duration)
		if parsed is None:
			return raw_duration

		seconds = int(parsed.total_seconds())
		if seconds % 86400 == 0:
			days = seconds // 86400
			return f"{days} gun"
		if seconds % 3600 == 0:
			hours = seconds // 3600
			return f"{hours} saat"
		if seconds % 60 == 0:
			minutes = seconds // 60
			return f"{minutes} dakika"
		return f"{seconds} saniye"

	def _clean_reason(self, reason: str) -> str:
		if not reason:
			return "Sebep belirtilmedi"
		parts = [part.strip() for part in reason.split("|") if part.strip()]
		filtered = [part for part in parts if not part.lower().startswith("sure=")]
		if not filtered:
			return "Sebep belirtilmedi"
		return " | ".join(filtered)

	def _action_label(self, action_type: str) -> str:
		return self._action_labels.get(action_type, action_type)

	async def _send_case_log(
		self,
		guild: discord.Guild,
		case: dict[str, Any],
		*,
		command_name: str | None = None,
		channel: discord.abc.GuildChannel | None = None,
	) -> None:
		settings = await self.repo.get_settings(guild.id)
		log_channel_id = settings.get("log_channel_id")
		if not log_channel_id:
			return
		command_channel = channel
		log_channel = guild.get_channel(int(log_channel_id))
		if not isinstance(log_channel, discord.TextChannel):
			return

		user = guild.get_member(case["user_id"])
		moderator = guild.get_member(case["moderator_id"])
		user_text = user.mention if user else f"<@{case['user_id']}>"
		moderator_text = moderator.mention if moderator else f"<@{case['moderator_id']}>"

		action_type = str(case.get("action_type", "bilinmiyor"))
		clean_reason = self._clean_reason(str(case.get("reason", "")))
		duration_text = self._extract_duration_from_reason(str(case.get("reason", "")))

		embed_color = discord.Color.red()
		if action_type in {"unmute", "unmute_auto", "untimeout", "unban"}:
			embed_color = discord.Color.green()
		elif action_type == "warn":
			embed_color = discord.Color.orange()

		embed = discord.Embed(
			title="🧾 Moderasyon Kaydi",
			description=f"**{self._action_label(action_type)}** islemi kaydedildi.",
			color=embed_color,
			timestamp=self._now_utc(),
		)
		embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else None)
		embed.add_field(name="Kayit ID", value=f"#{case['id']}", inline=True)
		embed.add_field(name="Islem", value=self._action_label(action_type), inline=True)
		embed.add_field(name="Hedef", value=f"{user_text}\nID: {case['user_id']}", inline=False)
		embed.add_field(name="Yetkili", value=f"{moderator_text}\nID: {case['moderator_id']}", inline=False)
		embed.add_field(name="Sebep", value=clean_reason, inline=False)
		embed.add_field(name="Sure", value=duration_text or "-", inline=True)
		embed.add_field(name="Komut", value=f"/{command_name}" if command_name else "-", inline=True)
		embed.add_field(name="Kanal", value=command_channel.mention if command_channel is not None else "-", inline=True)
		embed.set_footer(text=f"Sunucu ID: {guild.id}")

		await log_channel.send(embed=embed)

	async def _ctx_send(
		self,
		ctx: commands.Context,
		*,
		content: str | None = None,
		embed: discord.Embed | None = None,
		ephemeral: bool = False,
	) -> None:
		if ctx.interaction is not None:
			if ctx.interaction.response.is_done():
				try:
					await ctx.interaction.followup.send(content=content, embed=embed, ephemeral=ephemeral)
				except (discord.NotFound, discord.HTTPException):
					await ctx.send(content=content, embed=embed)
				return
			try:
				await ctx.interaction.response.send_message(content=content, embed=embed, ephemeral=ephemeral)
			except (discord.NotFound, discord.HTTPException):
				try:
					await ctx.interaction.followup.send(content=content, embed=embed, ephemeral=ephemeral)
				except (discord.NotFound, discord.HTTPException):
					await ctx.send(content=content, embed=embed)
			return

		await ctx.send(content=content, embed=embed)

	def _parse_sure(self, raw: str) -> timedelta | None:
		match = self._duration_re.match((raw or "").strip())
		if not match:
			return None

		value = int(match.group(1))
		unit = match.group(2).lower()
		if value <= 0:
			return None

		if unit == "s":
			return timedelta(seconds=value)
		if unit == "m":
			return timedelta(minutes=value)
		if unit == "h":
			return timedelta(hours=value)
		if unit == "d":
			return timedelta(days=value)
		return None

	async def _check_mod_access(self, ctx: commands.Context) -> tuple[discord.Guild, discord.Member, dict[str, Any]] | None:
		if not ctx.guild or not isinstance(ctx.author, discord.Member):
			await self._ctx_send(ctx, content="Bu komut sadece sunucuda kullanilabilir.", ephemeral=True)
			return None

		if ctx.interaction is not None and not ctx.interaction.response.is_done():
			try:
				await ctx.interaction.response.defer(ephemeral=True)
			except discord.HTTPException:
				pass

		settings = await self.repo.get_settings(ctx.guild.id)
		if not settings.get("enabled"):
			await self._ctx_send(ctx, content="Moderasyon sistemi pasif. Once kurulum panelinden aktif edin.", ephemeral=True)
			return None

		if not self._can_use_moderation(ctx.author, settings):
			try:
				command_name = ctx.command.qualified_name if ctx.command is not None else "bilinmiyor"
				case = await self.repo.create_case(
					ctx.guild.id,
					user_id=ctx.author.id,
					moderator_id=ctx.author.id,
					action_type="unauthorized_attempt",
					reason=f"Yetkisiz yetkili komutu denemesi: /{command_name}",
				)
				await self._send_case_log(ctx.guild, case, command_name=command_name, channel=ctx.channel)
			except Exception:
				pass
			await self._ctx_send(ctx, content="Bu komut icin yetkiniz yok.", ephemeral=True)
			return None

		return ctx.guild, ctx.author, settings

	async def build_setup_embed(self, guild: discord.Guild) -> discord.Embed:
		settings = await self.repo.get_settings(guild.id)
		case_count = await self.repo.get_case_count(guild.id)

		muted_role = guild.get_role(settings["muted_role_id"]) if settings["muted_role_id"] else None
		log_channel = guild.get_channel(settings["log_channel_id"]) if settings["log_channel_id"] else None

		status_text = "Aktif" if settings["enabled"] else "Pasif"
		embed = discord.Embed(
			title="🛡️ Yetkili Moderasyon Kurulum",
			description="Panel uzerinden ayarlari yapip sistemi aktif edebilirsiniz.",
			color=discord.Color.green() if settings["enabled"] else discord.Color.orange(),
		)
		image_url = _normalize_image_url(KURULUM_PANEL_IMAGE_URL)
		if image_url:
			embed.set_image(url=image_url)

		embed.add_field(name="Durum", value=status_text, inline=False)
		embed.add_field(name="Komut Yetkisi", value="Ban Uyeleri veya Yonetici", inline=True)
		embed.add_field(
			name="Susturma Rolu",
			value=muted_role.mention if muted_role else "Ayarlanmadi",
			inline=True,
		)
		embed.add_field(
			name="Log Kanali",
			value=log_channel.mention if log_channel else "Ayarlanmadi",
			inline=False,
		)
		embed.add_field(
			name="Toplam Ceza Kaydi",
			value=str(case_count),
			inline=False,
		)
		return embed

	@commands.hybrid_command(name="uyar", description="Kullaniciya uyari verir")
	@app_commands.describe(uye="Uyarilacak uye", sebep="Uyari sebebi")
	async def uyar(self, ctx: commands.Context, uye: discord.Member, *, sebep: str) -> None:
		state = await self._check_mod_access(ctx)
		if state is None:
			return
		guild, moderator, _settings = state

		case = await self.repo.create_case(
			guild.id,
			user_id=uye.id,
			moderator_id=moderator.id,
			action_type="warn",
			reason=sebep,
		)
		await self._send_case_log(guild, case, command_name="uyar", channel=ctx.channel)

		embed = discord.Embed(title="✅ Uyari Verildi", color=discord.Color.orange())
		embed.add_field(name="Kayit ID", value=f"#{case['id']}", inline=True)
		embed.add_field(name="Uye", value=uye.mention, inline=True)
		embed.add_field(name="Sebep", value=sebep, inline=False)
		await self._ctx_send(ctx, embed=embed, ephemeral=True)

	@commands.hybrid_command(name="uyarilar", description="Kullanicinin gecmis uyarilarini gosterir")
	@app_commands.describe(uye="Uyarilari goruntulenecek uye")
	async def uyarilar(self, ctx: commands.Context, uye: discord.Member) -> None:
		state = await self._check_mod_access(ctx)
		if state is None:
			return
		guild, _moderator, _settings = state

		warnings = await self.repo.get_user_warnings(guild.id, uye.id, limit=15)
		if not warnings:
			await self._ctx_send(ctx, content="Bu kullanicinin uyari kaydi yok.", ephemeral=True)
			return

		embed = discord.Embed(title=f"⚠️ Uyarilar - {uye.display_name}", color=discord.Color.orange())
		for case in warnings:
			mod_text = f"<@{case['moderator_id']}>"
			embed.add_field(
				name=f"#{case['id']}",
				value=f"Yetkili: {mod_text}\nSebep: {case['reason']}",
				inline=False,
			)
		await self._ctx_send(ctx, embed=embed, ephemeral=True)

	@commands.hybrid_command(name="uyarisil", description="Belirli bir uyari kaydini siler")
	@app_commands.describe(kayit_id="Silinecek uyari kayit ID")
	async def uyarisil(self, ctx: commands.Context, kayit_id: int) -> None:
		state = await self._check_mod_access(ctx)
		if state is None:
			return
		guild, _moderator, _settings = state

		case = await self.repo.get_case_by_id(guild.id, kayit_id)
		if case is None or case["action_type"] != "warn":
			await self._ctx_send(ctx, content="Bu ID ile uyari kaydi bulunamadi.", ephemeral=True)
			return

		deleted = await self.repo.delete_case_by_id(guild.id, kayit_id)
		if not deleted:
			await self._ctx_send(ctx, content="Uyari kaydi silinemedi.", ephemeral=True)
			return

		await self._ctx_send(ctx, content=f"✅ #{kayit_id} uyari kaydi silindi.", ephemeral=True)

	@commands.hybrid_command(name="sustur", description="Kullaniciyi belirli sure susturma rolu ile susturur")
	@app_commands.describe(uye="Susturulacak uye", sure="Ornek: 10m, 2h, 1d", sebep="Susturma sebebi")
	async def sustur(self, ctx: commands.Context, uye: discord.Member, sure: str, *, sebep: str) -> None:
		state = await self._check_mod_access(ctx)
		if state is None:
			return
		guild, moderator, _settings = state

		duration = self._parse_sure(sure)
		if duration is None:
			await self._ctx_send(ctx, content="Gecersiz sure. Ornek: 10m, 2h, 1d", ephemeral=True)
			return

		can_punish, reason = self._can_punish_target(
			guild=guild,
			actor=moderator,
			target=uye,
			settings=_settings,
			action="mute_role",
		)
		if not can_punish:
			await self._ctx_send(ctx, content=reason or "Bu kullaniciya islem uygulanamaz.", ephemeral=True)
			return

		muted_role_id = _settings.get("muted_role_id")
		if muted_role_id is None:
			await self._ctx_send(ctx, content="Susturma icin once susturma rolunu ayarlayin.", ephemeral=True)
			return

		muted_role = guild.get_role(int(muted_role_id))
		if muted_role is None:
			await self._ctx_send(ctx, content="Susturma rolu bulunamadi. Kurulumdan tekrar secin.", ephemeral=True)
			return

		await self._ensure_muted_role_channel_permissions(guild, muted_role)

		state = await self.repo.get_mute_state(guild.id, uye.id)
		stored_role_ids: list[int]
		if state is not None and muted_role in uye.roles:
			stored_role_ids = [int(role_id) for role_id in state["stored_role_ids"]]
		else:
			roles_to_remove = self._extract_removable_roles(uye, muted_role)
			stored_role_ids = [role.id for role in roles_to_remove]
			if roles_to_remove:
				try:
					await uye.remove_roles(*roles_to_remove, reason=f"{moderator}: {sebep}")
				except discord.Forbidden:
					await self._ctx_send(ctx, content="Kullanicinin rollerini kaldirma yetkim yok.", ephemeral=True)
					return
				except discord.HTTPException:
					await self._ctx_send(ctx, content="Roller kaldirilirken hata olustu.", ephemeral=True)
					return

		try:
			if muted_role not in uye.roles:
				await uye.add_roles(muted_role, reason=f"{moderator}: {sebep}")
		except discord.Forbidden:
			await self._ctx_send(ctx, content="Bu kullaniciyi susturma yetkim yok.", ephemeral=True)
			return
		except discord.HTTPException:
			await self._ctx_send(ctx, content="Susturma islemi basarisiz oldu.", ephemeral=True)
			return

		unmute_at = self._now_utc() + duration
		await self.repo.upsert_mute_state(
			guild.id,
			uye.id,
			stored_role_ids=stored_role_ids,
			unmute_at=unmute_at,
			moderator_id=moderator.id,
			reason=sebep,
		)

		case = await self.repo.create_case(
			guild.id,
			user_id=uye.id,
			moderator_id=moderator.id,
			action_type="mute_role",
			reason=f"{sebep} | sure={sure}",
		)
		await self._send_case_log(guild, case, command_name="sustur", channel=ctx.channel)
		await self._ctx_send(ctx, content=f"✅ {uye.mention} susturma rolu ile {sure} sure susturuldu.", ephemeral=True)

	@commands.hybrid_command(name="zamanasimi", description="Kullaniciyi belirli sure zaman asimina alir")
	@app_commands.describe(uye="Zaman asimina alinacak uye", sure="Ornek: 10m, 2h, 1d", sebep="Zaman asimi sebebi")
	async def zamanasimi(self, ctx: commands.Context, uye: discord.Member, sure: str, *, sebep: str) -> None:
		state = await self._check_mod_access(ctx)
		if state is None:
			return
		guild, moderator, _settings = state

		duration = self._parse_sure(sure)
		if duration is None:
			await self._ctx_send(ctx, content="Gecersiz sure. Ornek: 10m, 2h, 1d", ephemeral=True)
			return

		can_punish, reason = self._can_punish_target(
			guild=guild,
			actor=moderator,
			target=uye,
			settings=_settings,
			action="timeout",
		)
		if not can_punish:
			await self._ctx_send(ctx, content=reason or "Bu kullaniciya islem uygulanamaz.", ephemeral=True)
			return

		try:
			await uye.timeout(duration, reason=f"{moderator}: {sebep}")
		except discord.Forbidden:
			await self._ctx_send(ctx, content="Bu kullaniciyi zaman asimina alma yetkim yok.", ephemeral=True)
			return
		except discord.HTTPException:
			await self._ctx_send(ctx, content="Zaman asimi islemi basarisiz oldu.", ephemeral=True)
			return

		case = await self.repo.create_case(
			guild.id,
			user_id=uye.id,
			moderator_id=moderator.id,
			action_type="timeout",
			reason=f"{sebep} | sure={sure}",
		)
		await self._send_case_log(guild, case, command_name="zamanasimi", channel=ctx.channel)
		await self._ctx_send(ctx, content=f"✅ {uye.mention} {sure} sure zaman asimina alindi.", ephemeral=True)

	@commands.hybrid_command(name="susturkaldir", description="Kullanicinin susturmasini kaldirir")
	@app_commands.describe(uye="Susturmasi kaldirilacak uye", sebep="Islem sebebi")
	async def susturkaldir(self, ctx: commands.Context, uye: discord.Member, *, sebep: str = "Sebep belirtilmedi") -> None:
		state = await self._check_mod_access(ctx)
		if state is None:
			return
		guild, moderator, _settings = state

		try:
			await self._remove_muted_role_and_restore(
				guild=guild,
				member=uye,
				reason=f"{moderator}: {sebep}",
				moderator_id=moderator.id,
				action_type="unmute",
			)
		except discord.Forbidden:
			await self._ctx_send(ctx, content="Bu kullanicinin susturmasini kaldirma yetkim yok.", ephemeral=True)
			return
		except discord.HTTPException:
			await self._ctx_send(ctx, content="Susturma kaldirma islemi basarisiz oldu.", ephemeral=True)
			return

		await self._ctx_send(ctx, content=f"✅ {uye.mention} icin susturma kaldirildi ve eski rolleri yuklendi.", ephemeral=True)

	@commands.hybrid_command(name="zamanasimikaldir", description="Kullanicinin zaman asimini kaldirir")
	@app_commands.describe(uye="Zaman asimi kaldirilacak uye", sebep="Islem sebebi")
	async def zamanasimikaldir(self, ctx: commands.Context, uye: discord.Member, *, sebep: str = "Sebep belirtilmedi") -> None:
		state = await self._check_mod_access(ctx)
		if state is None:
			return
		guild, moderator, _settings = state

		try:
			await uye.timeout(None, reason=f"{moderator}: {sebep}")
		except discord.Forbidden:
			await self._ctx_send(ctx, content="Bu kullanicinin zaman asimini kaldirma yetkim yok.", ephemeral=True)
			return
		except discord.HTTPException:
			await self._ctx_send(ctx, content="Zaman asimi kaldirma islemi basarisiz oldu.", ephemeral=True)
			return

		case = await self.repo.create_case(
			guild.id,
			user_id=uye.id,
			moderator_id=moderator.id,
			action_type="untimeout",
			reason=sebep,
		)
		await self._send_case_log(guild, case, command_name="zamanasimikaldir", channel=ctx.channel)
		await self._ctx_send(ctx, content=f"✅ {uye.mention} icin zaman asimi kaldirildi.", ephemeral=True)

	@commands.hybrid_command(name="at", description="Kullaniciyi sunucudan atar")
	@app_commands.describe(uye="Atilacak uye", sebep="Atma sebebi")
	async def at(self, ctx: commands.Context, uye: discord.Member, *, sebep: str) -> None:
		state = await self._check_mod_access(ctx)
		if state is None:
			return
		guild, moderator, _settings = state

		can_punish, reason = self._can_punish_target(
			guild=guild,
			actor=moderator,
			target=uye,
			settings=_settings,
			action="kick",
		)
		if not can_punish:
			await self._ctx_send(ctx, content=reason or "Bu kullaniciya islem uygulanamaz.", ephemeral=True)
			return

		try:
			await uye.kick(reason=f"{moderator}: {sebep}")
		except discord.Forbidden:
			await self._ctx_send(ctx, content="Bu kullaniciyi atma yetkim yok.", ephemeral=True)
			return
		except discord.HTTPException:
			await self._ctx_send(ctx, content="Kullanici atilamadi.", ephemeral=True)
			return

		case = await self.repo.create_case(
			guild.id,
			user_id=uye.id,
			moderator_id=moderator.id,
			action_type="kick",
			reason=sebep,
		)
		await self._send_case_log(guild, case, command_name="at", channel=ctx.channel)
		await self._ctx_send(ctx, content=f"✅ {uye} sunucudan atildi.", ephemeral=True)

	@commands.hybrid_command(name="yasakla", description="Kullaniciyi sunucudan yasaklar")
	@app_commands.describe(uye="Yasaklanacak uye", sebep="Yasaklama sebebi", mesaj_sil_gun="Kac gunluk mesaj silinsin (0-7)")
	async def yasakla(
		self,
		ctx: commands.Context,
		uye: discord.Member,
		mesaj_sil_gun: int = 0,
		*,
		sebep: str,
	) -> None:
		state = await self._check_mod_access(ctx)
		if state is None:
			return
		guild, moderator, _settings = state

		delete_days = max(0, min(mesaj_sil_gun, 7))
		can_punish, reason = self._can_punish_target(
			guild=guild,
			actor=moderator,
			target=uye,
			settings=_settings,
			action="ban",
		)
		if not can_punish:
			await self._ctx_send(ctx, content=reason or "Bu kullaniciya islem uygulanamaz.", ephemeral=True)
			return

		try:
			await guild.ban(uye, reason=f"{moderator}: {sebep}", delete_message_days=delete_days)
		except discord.Forbidden:
			await self._ctx_send(ctx, content="Bu kullaniciyi yasaklama yetkim yok.", ephemeral=True)
			return
		except discord.HTTPException:
			await self._ctx_send(ctx, content="Kullanici yasaklanamadi.", ephemeral=True)
			return

		case = await self.repo.create_case(
			guild.id,
			user_id=uye.id,
			moderator_id=moderator.id,
			action_type="ban",
			reason=sebep,
		)
		await self._send_case_log(guild, case, command_name="yasakla", channel=ctx.channel)
		await self._ctx_send(ctx, content=f"✅ {uye} yasaklandi.", ephemeral=True)

	@commands.hybrid_command(name="yasakkaldir", description="Kullanici banini kaldirir")
	@app_commands.describe(kullanici_id="Ban kaldirilacak kullanici ID", sebep="Ban kaldirma sebebi")
	async def yasakkaldir(self, ctx: commands.Context, kullanici_id: int, *, sebep: str = "Sebep belirtilmedi") -> None:
		state = await self._check_mod_access(ctx)
		if state is None:
			return
		guild, moderator, _settings = state

		try:
			await guild.unban(discord.Object(id=kullanici_id), reason=f"{moderator}: {sebep}")
		except discord.NotFound:
			await self._ctx_send(ctx, content="Bu ID icin aktif ban bulunamadi.", ephemeral=True)
			return
		except discord.Forbidden:
			await self._ctx_send(ctx, content="Ban kaldirma yetkim yok.", ephemeral=True)
			return
		except discord.HTTPException:
			await self._ctx_send(ctx, content="Ban kaldirma islemi basarisiz oldu.", ephemeral=True)
			return

		case = await self.repo.create_case(
			guild.id,
			user_id=kullanici_id,
			moderator_id=moderator.id,
			action_type="unban",
			reason=sebep,
		)
		await self._send_case_log(guild, case, command_name="yasakkaldir", channel=ctx.channel)
		await self._ctx_send(ctx, content=f"✅ {kullanici_id} ID icin ban kaldirildi.", ephemeral=True)

	@commands.hybrid_command(name="cezalar", description="Kullanicinin tum ceza gecmisini gosterir")
	@app_commands.describe(uye="Ceza gecmisi goruntulenecek uye")
	async def cezalar(self, ctx: commands.Context, uye: discord.Member) -> None:
		state = await self._check_mod_access(ctx)
		if state is None:
			return
		guild, _moderator, _settings = state

		cases = await self.repo.get_user_cases(guild.id, uye.id, limit=20)
		if not cases:
			await self._ctx_send(ctx, content="Bu kullanicinin ceza kaydi yok.", ephemeral=True)
			return

		embed = discord.Embed(title=f"🧾 Cezalar - {uye.display_name}", color=discord.Color.blurple())
		for case in cases:
			action_label = self._action_label(str(case["action_type"]))
			clean_reason = self._clean_reason(str(case["reason"]))
			duration_text = self._extract_duration_from_reason(str(case["reason"]))
			value_text = f"Yetkili: <@{case['moderator_id']}>\nSebep: {clean_reason}"
			if duration_text:
				value_text += f"\nSure: {duration_text}"
			embed.add_field(
				name=f"#{case['id']} - {action_label}",
				value=value_text,
				inline=False,
			)
		await self._ctx_send(ctx, embed=embed, ephemeral=True)


async def open_moderation_setup_panel(interaction: discord.Interaction) -> None:
	cog = interaction.client.get_cog("YetkiliMod")
	if cog is None or not isinstance(cog, YetkiliMod):
		await interaction.response.send_message(
			"Moderasyon kurulum sistemi su an hazir degil.",
			ephemeral=True,
		)
		return

	if not interaction.guild or not isinstance(interaction.user, discord.Member):
		await interaction.response.send_message(
			"Bu panel sadece sunucuda acilabilir.",
			ephemeral=True,
		)
		return

	if not cog._is_authorized(interaction.user):
		await interaction.response.send_message(
			"Bu paneli acmak icin Ban Uyeleri yetkisi gerekiyor.",
			ephemeral=True,
		)
		return

	embed = await cog.build_setup_embed(interaction.guild)
	await interaction.response.edit_message(
		embed=embed,
		view=ModerationSetupView(cog, interaction.guild, interaction.user.id),
	)


async def setup(bot: commands.Bot) -> None:
	dsn = getattr(bot, "postgres_dsn", None)
	if not dsn:
		raise RuntimeError("postgres_dsn bot uzerinde tanimli degil")

	cog = YetkiliMod(bot, dsn)
	await cog.repo.initialize()
	await bot.add_cog(cog)
	cog._start_mute_watcher()
