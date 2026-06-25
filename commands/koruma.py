import discord
from discord.ext import commands
from discord import app_commands
import re
import aiohttp
import base64
import asyncio
import datetime
from urllib.parse import urlparse
import logging
import importlib
from collections import defaultdict

import asyncpg

import config
from config import VT_API_KEY, HYBRID_ANALYSIS_API_KEY

logger = logging.getLogger(__name__)


def normalize_domain(value: str) -> str:
    """URL veya domain girdisini güvenli, karşılaştırılabilir domain biçimine çevirir."""
    raw = (value or "").strip().lower()
    if not raw:
        return ""

    parsed = urlparse(raw if "://" in raw else f"//{raw}")
    domain = (parsed.hostname or "").strip().rstrip(".")
    return domain[4:] if domain.startswith("www.") else domain


def normalize_url(value: str) -> str:
    """Şemasız bağlantıları denetim için HTTP URL biçimine getirir."""
    raw = (value or "").strip()
    if not raw:
        return ""
    return raw if raw.lower().startswith(("http://", "https://")) else f"http://{raw}"

async def go_back_to_main_setup(interaction: discord.Interaction) -> None:
    """Mevcut mesajı merkezi kurulum paneline geri çevirir."""
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "❌ Ana kurulum paneli yalnızca bir sunucuda açılabilir.",
            ephemeral=True,
        )
        return

    try:
        kurulum_module = importlib.import_module("commands.kurulum")
        kurulum_cog = interaction.client.get_cog("KurulumCog")

        if kurulum_cog is None:
            raise RuntimeError("KurulumCog yüklü değil")

        build_main_embed = getattr(kurulum_cog, "build_main_embed", None)
        build_status_embed = getattr(
            kurulum_cog,
            "build_system_status_embed",
            None,
        )
        view_class = getattr(kurulum_module, "MerkeziKurulumView", None)

        if not callable(build_main_embed):
            raise RuntimeError("Ana kurulum embed üreticisi bulunamadı")
        if not callable(build_status_embed):
            raise RuntimeError("Durum embed üreticisi bulunamadı")
        if view_class is None:
            raise RuntimeError("MerkeziKurulumView bulunamadı")

        main_embed = build_main_embed()
        status_embed = await build_status_embed(guild)
        view = view_class(
            cog=kurulum_cog,
            owner_id=interaction.user.id,
            guild_id=guild.id,
        )

        await interaction.response.edit_message(
            content=None,
            embeds=[main_embed, status_embed],
            view=view,
        )

        try:
            view.message = await interaction.original_response()
        except discord.HTTPException:
            pass

    except Exception:
        logger.exception(
            "Ana kurulum paneline dönülemedi (guild=%s, user=%s)",
            guild.id,
            interaction.user.id,
        )

        message = "❌ Ana kurulum paneline dönülemedi. Botu yeniden başlatıp tekrar deneyin."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


class KorumaRepository:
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
            raise RuntimeError("Koruma veritabanı bağlantısı kurulamadı")
        return self._pool

    async def _ensure_schema(self) -> None:
        pool = await self._require_pool()

        # Ana ayarlar tablosu
        await pool.execute(
            """
            CREATE TABLE IF NOT EXISTS tanzaku_koruma_settings (
                guild_id BIGINT PRIMARY KEY,
                enabled BOOLEAN NOT NULL DEFAULT FALSE,
                log_channel_id BIGINT,
                spam_protection BOOLEAN NOT NULL DEFAULT TRUE,
                caps_protection BOOLEAN NOT NULL DEFAULT TRUE,
                link_protection BOOLEAN NOT NULL DEFAULT TRUE,
                blacklist_protection BOOLEAN NOT NULL DEFAULT TRUE,
                max_mentions INTEGER DEFAULT 5,
                max_lines INTEGER DEFAULT 6,
                caps_percent INTEGER DEFAULT 70,
                spam_count INTEGER DEFAULT 4,
                spam_interval INTEGER DEFAULT 3,
                custom_blacklist TEXT DEFAULT 'amk,aq,orospu,pic,piç,sik,göt,oç,yarrak',
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )

        # Domain Whitelist tablosu
        await pool.execute(
            """
            CREATE TABLE IF NOT EXISTS tanzaku_whitelist (
                guild_id BIGINT,
                domain TEXT,
                added_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (guild_id, domain)
            )
            """
        )

        # Kanal Whitelist (Muaf Kanallar) tablosu
        await pool.execute(
            """
            CREATE TABLE IF NOT EXISTS tanzaku_channel_whitelist (
                guild_id BIGINT,
                channel_id BIGINT,
                added_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (guild_id, channel_id)
            )
            """
        )

        # Migration (eksik sütunlar için)
        migrations = [
            "ADD COLUMN IF NOT EXISTS log_channel_id BIGINT",
            "ADD COLUMN IF NOT EXISTS spam_protection BOOLEAN DEFAULT TRUE",
            "ADD COLUMN IF NOT EXISTS caps_protection BOOLEAN DEFAULT TRUE",
            "ADD COLUMN IF NOT EXISTS link_protection BOOLEAN DEFAULT TRUE",
            "ADD COLUMN IF NOT EXISTS blacklist_protection BOOLEAN DEFAULT TRUE",
            "ADD COLUMN IF NOT EXISTS max_mentions INTEGER DEFAULT 5",
            "ADD COLUMN IF NOT EXISTS max_lines INTEGER DEFAULT 6",
            "ADD COLUMN IF NOT EXISTS caps_percent INTEGER DEFAULT 70",
            "ADD COLUMN IF NOT EXISTS spam_count INTEGER DEFAULT 4",
            "ADD COLUMN IF NOT EXISTS spam_interval INTEGER DEFAULT 3",
            "ADD COLUMN IF NOT EXISTS custom_blacklist TEXT DEFAULT 'amk,aq,orospu,pic,piç,sik,göt,oç,yarrak'",
        ]
        for mig in migrations:
            try:
                await pool.execute(f"ALTER TABLE tanzaku_koruma_settings {mig};")
            except Exception as e:
                logger.debug(f"Migration atlandı veya zaten mevcut: {mig}. Hata: {e}")

    async def get_settings(self, guild_id: int) -> dict:
        pool = await self._require_pool()
        row = await pool.fetchrow("SELECT * FROM tanzaku_koruma_settings WHERE guild_id = $1", guild_id)
        
        if not row:
            default = {
                "enabled": False,
                "log_channel_id": None,
                "spam_protection": True,
                "caps_protection": True,
                "link_protection": True,
                "blacklist_protection": True,
                "max_mentions": 5,
                "max_lines": 6,
                "caps_percent": 70,
                "spam_count": 4,
                "spam_interval": 3,
                "custom_blacklist": "amk,aq,orospu,pic,piç,sik,göt,oç,yarrak"
            }
            await self.update_setting(guild_id, **default)
            return default
        return dict(row)

    async def update_setting(self, guild_id: int, **kwargs) -> None:
        if not kwargs:
            return
        pool = await self._require_pool()
        keys = list(kwargs.keys())
        values = list(kwargs.values())
        columns = ", ".join(keys)
        placeholders = ", ".join(f"${i+2}" for i in range(len(keys)))
        set_clause = ", ".join(f"{k} = ${i+2}" for i, k in enumerate(keys))

        query = f"""
            INSERT INTO tanzaku_koruma_settings (guild_id, {columns}, updated_at)
            VALUES ($1, {placeholders}, NOW())
            ON CONFLICT (guild_id) 
            DO UPDATE SET {set_clause}, updated_at = NOW()
        """
        await pool.execute(query, guild_id, *values)

    async def get_whitelist(self, guild_id: int) -> set:
        pool = await self._require_pool()
        rows = await pool.fetch("SELECT domain FROM tanzaku_whitelist WHERE guild_id = $1", guild_id)
        return {row["domain"] for row in rows}

    async def add_to_whitelist(self, guild_id: int, domain: str) -> bool:
        pool = await self._require_pool()
        domain = normalize_domain(domain)
        if not domain:
            return False

        try:
            result = await pool.execute(
                "INSERT INTO tanzaku_whitelist (guild_id, domain) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                guild_id, domain
            )
            return result != "INSERT 0 0"
        except Exception as exc:
            logger.error("Domain whitelist kaydı eklenemedi: %s", exc)
            return False

    async def remove_from_whitelist(self, guild_id: int, domain: str) -> bool:
        pool = await self._require_pool()
        domain = normalize_domain(domain)
        if not domain:
            return False

        result = await pool.execute(
            "DELETE FROM tanzaku_whitelist WHERE guild_id = $1 AND domain = $2",
            guild_id, domain
        )
        return result != "DELETE 0"

    async def clear_whitelist(self, guild_id: int):
        pool = await self._require_pool()
        await pool.execute("DELETE FROM tanzaku_whitelist WHERE guild_id = $1", guild_id)

    async def get_channel_whitelist(self, guild_id: int) -> set:
        pool = await self._require_pool()
        rows = await pool.fetch("SELECT channel_id FROM tanzaku_channel_whitelist WHERE guild_id = $1", guild_id)
        return {row["channel_id"] for row in rows}

    async def add_channel_to_whitelist(self, guild_id: int, channel_id: int) -> bool:
        pool = await self._require_pool()
        try:
            result = await pool.execute(
                "INSERT INTO tanzaku_channel_whitelist (guild_id, channel_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                guild_id, channel_id
            )
            return result != "INSERT 0 0"
        except Exception as exc:
            logger.error("Kanal whitelist kaydı eklenemedi: %s", exc)
            return False

    async def remove_channel_from_whitelist(self, guild_id: int, channel_id: int) -> bool:
        pool = await self._require_pool()
        result = await pool.execute(
            "DELETE FROM tanzaku_channel_whitelist WHERE guild_id = $1 AND channel_id = $2",
            guild_id, channel_id
        )
        return result != "DELETE 0"

    async def clear_channel_whitelist(self, guild_id: int):
        pool = await self._require_pool()
        await pool.execute("DELETE FROM tanzaku_channel_whitelist WHERE guild_id = $1", guild_id)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None


class TanzakuKoruma(commands.Cog):
    def __init__(self, bot: commands.Bot, dsn: str) -> None:
        self.bot = bot
        self.repo = KorumaRepository(dsn)

        self.phishtank_domains = set()
        self.kotu_uzantilar = {".exe", ".scr", ".bat", ".cmd", ".pif", ".com", ".js", ".vbs", ".zip", ".rar", ".7z", ".iso"}

        self.guvenilir_domainler = {
            "instagram.com", "tiktok.com", "twitter.com", "x.com", "kick.com", "twitch.tv",
            "youtube.com", "youtu.be", "tenor.com", "giphy.com", "discord.com", "discord.gg",
            "discordapp.com", "discord.gift", "canva.com", "spotify.com"
        }

        # Akıllı Önbellek Sistemi (Veritabanı yükünü düşürmek amacıyla)
        self.channel_whitelist_cache = {} # guild_id: set of channel_ids

        self.spam_cooldowns = defaultdict(list)
        self.mesaj_tekrarlari = defaultdict(
            lambda: {"son_mesaj": "", "tekrar_sayisi": 0, "son_zaman": 0.0}
        )
        
        self.temizlik_pattern = re.compile(r'[^a-zA-ZçğıöşüÇĞİÖŞÜ]')
        self.url_pattern = re.compile(
            r"(https?://[^\s]+|www\.[^\s]+|"
            r"discord\.gg/[A-Za-z0-9-]+|"
            r"discord(?:app)?\.com/invite/[A-Za-z0-9-]+)",
            re.IGNORECASE,
        )

        self._initialize_task = asyncio.create_task(self._initialize())
        self.update_task: asyncio.Task | None = None

    async def cog_unload(self) -> None:
        """Arka plan görevlerini ve PostgreSQL havuzunu güvenli biçimde kapatır."""
        for task in (self._initialize_task, self.update_task):
            if task is not None and not task.done():
                task.cancel()

        await self.repo.close()

    async def get_setup_status(self, guild_id: int) -> bool:
        """Merkezi kurulum paneline sunucu bazlı aktiflik durumu sağlar."""
        settings = await self.repo.get_settings(guild_id)
        return bool(settings.get("enabled", False))

    async def _initialize(self):
        await self.phishtank_veritabanini_guncelle()
        self.update_task = asyncio.create_task(self._periodic_update())

    async def _periodic_update(self):
        while True:
            await asyncio.sleep(2700)
            await self.phishtank_veritabanini_guncelle()

    async def phishtank_veritabanini_guncelle(self):
        url = "https://data.phishtank.com/data/online-phishing.json"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=15) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        self.phishtank_domains.clear()
                        for item in data:
                            if u := item.get("url"):
                                try:
                                    d = urlparse(u).netloc.lower()
                                    if d:
                                        self.phishtank_domains.add(d)
                                except:
                                    pass
        except Exception as e:
            logger.error(f"PhishTank hatası: {e}")

    def guvenilir_mi(self, url: str) -> bool:
        domain = normalize_domain(url)
        if not domain:
            return False
        return domain in self.guvenilir_domainler or any(
            domain.endswith(f".{trusted_domain}")
            for trusted_domain in self.guvenilir_domainler
        )

    async def domain_whitelistte_mi(self, guild_id: int | None, url: str) -> bool:
        if guild_id is None:
            return False

        domain = normalize_domain(url)
        if not domain:
            return False

        whitelist = await self.repo.get_whitelist(guild_id)
        return domain in whitelist or any(
            domain.endswith(f".{allowed_domain}")
            for allowed_domain in whitelist
        )

    def tehlikeli_uzanti_mi(self, url: str) -> bool:
        try:
            path = urlparse(normalize_url(url)).path.lower()
            return any(path.endswith(ext) for ext in self.kotu_uzantilar)
        except Exception:
            return False

    async def link_kontrol_et(self, url: str, guild_id: int | None = None):
        kontrol_url = normalize_url(url)
        domain = normalize_domain(kontrol_url)
        if not kontrol_url or not domain:
            return True, "Geçersiz veya çözümlenemeyen bağlantı"

        if self.guvenilir_mi(kontrol_url):
            return False, "Sistem güvenilir domain listesinde"
        if await self.domain_whitelistte_mi(guild_id, kontrol_url):
            return False, "Sunucu domain whitelist listesinde"
        if self.tehlikeli_uzanti_mi(kontrol_url):
            return True, "Tehlikeli dosya uzantısı"
        if domain in self.phishtank_domains:
            return True, "PhishTank kara listesinde"

        asyncio.create_task(self.check_apis_background(kontrol_url))
        return True, "İzin verilmeyen dış bağlantı"

    async def check_apis_background(self, url: str):
        try:
            await asyncio.gather(self.check_virustotal(url), self.check_hybrid_analysis(url), return_exceptions=True)
        except:
            pass

    async def check_virustotal(self, url: str) -> bool:
        if not VT_API_KEY: return False
        try:
            url_id = base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")
            headers = {"x-apikey": VT_API_KEY}
            async with aiohttp.ClientSession() as session:
                async with session.get(f"https://www.virustotal.com/api/v3/urls/{url_id}", headers=headers, timeout=6) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        stats = data.get("data", {}).get("attributes", {}).get("last_analysis_stats", {})
                        return stats.get("malicious", 0) > 0 or stats.get("phishing", 0) > 0
        except:
            pass
        return False

    async def check_hybrid_analysis(self, url: str) -> bool:
        if not HYBRID_ANALYSIS_API_KEY: return False
        try:
            headers = {"api-key": HYBRID_ANALYSIS_API_KEY}
            async with aiohttp.ClientSession() as session:
                async with session.post("https://www.hybrid-analysis.com/api/v2/search/terms", headers=headers, data={"url": url}, timeout=6) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if isinstance(data, list) and data:
                            return data[0].get("verdict") in ["malicious", "suspicious"]
        except:
            pass
        return False

    def _is_exempt(self, member: discord.Member) -> bool:
        return member.guild_permissions.administrator or member.guild_permissions.manage_messages

    async def is_channel_whitelisted(self, guild_id: int, channel_id: int) -> bool:
        """Kanalın muaf listede olup olmadığını önbellek destekli kontrol eder."""
        if guild_id not in self.channel_whitelist_cache:
            channels = await self.repo.get_channel_whitelist(guild_id)
            self.channel_whitelist_cache[guild_id] = channels
        return channel_id in self.channel_whitelist_cache[guild_id]

    async def build_setup_embed(
        self,
        guild_id: int,
        settings: dict | None = None,
    ) -> discord.Embed:
        """Koruma sisteminin güncel ayarlarını kompakt ve açıklayıcı gösterir."""
        s = settings or await self.repo.get_settings(guild_id)

        system_enabled = bool(s.get("enabled", False))
        system_status = "🟢 Aktif" if system_enabled else "🔴 Kapalı"
        log_channel_text = (
            f"<#{s['log_channel_id']}>"
            if s.get("log_channel_id")
            else "⚠️ Ayarlanmamış"
        )

        protection_keys = (
            "link_protection",
            "spam_protection",
            "caps_protection",
            "blacklist_protection",
        )
        active_count = sum(bool(s.get(key, True)) for key in protection_keys)

        link_icon = "✅" if s.get("link_protection", True) else "❌"
        spam_icon = "✅" if s.get("spam_protection", True) else "❌"
        caps_icon = "✅" if s.get("caps_protection", True) else "❌"
        blacklist_icon = "✅" if s.get("blacklist_protection", True) else "❌"

        embed = discord.Embed(
            title="🔰 Tanzaku Güvenlik ve Koruma Sistemi",
            description=(
                "Sunucu güvenlik katmanlarını tek panelden yönetin. "
                "Ayarlar PostgreSQL üzerinden sunucuya özel olarak uygulanır."
            ),
            color=discord.Color.green() if system_enabled else discord.Color.red(),
            timestamp=discord.utils.utcnow(),
        )

        embed.add_field(
            name="⚙️ Sistem Ayarları",
            value=(
                f"🛡️ **Sistem Durumu:** {system_status}\n"
                f"📁 **Log Kanalı:** {log_channel_text}\n"
                f"🔰 **Koruma Durumu:** {active_count}/4 katman açık"
            ),
            inline=False,
        )

        embed.add_field(
            name="🔰 Koruma Katmanları",
            value=(
                f"{link_icon} **Bağlantı ve Reklam Koruması**\n"
                "İzinsiz bağlantıları, Discord davetlerini ve zararlı dosya URL'lerini engeller.\n\n"
                f"{spam_icon} **Spam ve Hızlı Yazma Koruması**\n"
                "Tekrarlanan mesajları, flood davranışını ve hızlı mesaj trafiğini engeller.\n\n"
                f"{caps_icon} **Büyük Harf ve Metin Düzeni Koruması**\n"
                "Aşırı büyük harf, yoğun etiket ve gereksiz satır kullanımını engeller.\n\n"
                f"{blacklist_icon} **Küfür ve Yasaklı Kelime Koruması**\n"
                "Küfür, hakaret ve tanımlanmış yasaklı kelimeleri otomatik engeller."
            ),
            inline=False,
        )

        embed.set_footer(
            text=(
                "Buton renkleri güncel durumu gösterir: "
                "yeşil açık, gri kapalı."
            )
        )
        return embed

    async def build_channel_whitelist_embed(self, guild_id: int) -> discord.Embed:
        """Muaf kanalların listesini gösteren şık bir embed oluşturur."""
        if guild_id not in self.channel_whitelist_cache:
            channels = await self.repo.get_channel_whitelist(guild_id)
            self.channel_whitelist_cache[guild_id] = channels
        else:
            channels = self.channel_whitelist_cache[guild_id]

        channel_mentions = [f"<#{cid}>" for cid in channels]
        channels_str = " ".join(channel_mentions) if channel_mentions else "🚫 Muaf tutulan kanal bulunmuyor."

        embed = discord.Embed(
            title="🛡️ Tanzaku Muaf Kanallar (Whitelist)",
            description="Aşağıdaki listede bulunan kanallarda koruma filtreleri **asla çalışmaz** ve bot herhangi bir müdahalede bulunmaz.",
            color=discord.Color.blue()
        )
        embed.add_field(name="📋 Muaf Kanallar Listesi", value=channels_str, inline=False)
        embed.set_footer(text="Aşağıdaki butonları kullanarak muaf kanalları pratik bir şekilde düzenleyebilirsiniz.")
        return embed

    async def _ceza_uygula(
        self,
        message: discord.Message,
        filtre_adi: str,
        detay: str,
        settings: dict | None = None,
    ) -> None:
        """Mesajı siler, kullanıcıyı susturur ve yapılandırılmış kanala log gönderir."""
        guild = message.guild
        if guild is None or not isinstance(message.author, discord.Member):
            return

        original_content = (message.content or "").strip()
        delete_success = False
        timeout_success = False

        try:
            await message.delete()
            delete_success = True
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            logger.warning(
                "Koruma mesajı silemedi (guild=%s, message=%s)",
                guild.id,
                message.id,
            )

        try:
            await message.author.timeout(
                datetime.timedelta(hours=1),
                reason=f"Tanzaku - {filtre_adi}: {detay}",
            )
            timeout_success = True
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(
                "Koruma timeout uygulayamadı (guild=%s, user=%s)",
                guild.id,
                message.author.id,
            )

        try:
            await message.channel.send(
                (
                    f"⚠️ {message.author.mention} kullanıcısının mesajı "
                    f"`{filtre_adi}` nedeniyle engellendi."
                ),
                delete_after=8,
            )
        except discord.HTTPException:
            pass

        s = settings or await self.repo.get_settings(guild.id)
        log_channel_id = s.get("log_channel_id")
        if not log_channel_id:
            return

        log_channel = guild.get_channel(int(log_channel_id))
        if not isinstance(log_channel, discord.TextChannel):
            return

        log_embed = discord.Embed(
            title="🛡️ Tanzaku Koruma Müdahalesi",
            color=discord.Color.red(),
            timestamp=discord.utils.utcnow(),
        )
        log_embed.add_field(
            name="Kullanıcı",
            value=f"{message.author.mention}\n`{message.author.id}`",
            inline=True,
        )
        log_embed.add_field(
            name="Kanal",
            value=message.channel.mention,
            inline=True,
        )
        log_embed.add_field(
            name="Filtre",
            value=filtre_adi,
            inline=True,
        )
        log_embed.add_field(
            name="Tespit",
            value=detay[:1024],
            inline=False,
        )
        log_embed.add_field(
            name="Mesaj İçeriği",
            value=(original_content[:1000] or "*İçerik yok*"),
            inline=False,
        )
        log_embed.add_field(
            name="Uygulanan İşlem",
            value=(
                f"Mesaj silme: {'✅' if delete_success else '❌'}\n"
                f"1 saat timeout: {'✅' if timeout_success else '❌'}"
            ),
            inline=False,
        )

        try:
            await log_channel.send(embed=log_embed)
        except discord.HTTPException:
            logger.exception(
                "Koruma logu gönderilemedi (guild=%s, channel=%s)",
                guild.id,
                log_channel.id,
            )

    def _blacklist_match(self, content: str, blacklist_text: str) -> str | None:
        """Yasaklı kelimeyi doğrudan veya basit karakter gizlemeleri içinde bulur."""
        normalized_content = content.casefold()
        tokens = {
            self.temizlik_pattern.sub("", token.casefold())
            for token in re.findall(r"[a-zA-ZçğıöşüÇĞİÖŞÜ0-9]+", normalized_content)
        }
        compact_content = self.temizlik_pattern.sub("", normalized_content)

        for raw_word in blacklist_text.split(","):
            word = self.temizlik_pattern.sub("", raw_word.casefold().strip())
            if not word:
                continue

            if word in tokens:
                return raw_word.strip()

            # Çok kısa ifadelerde alt dize kontrolü yanlış pozitif üretebilir.
            if len(word) >= 4 and word in compact_content:
                return raw_word.strip()

        return None

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return

        if not isinstance(message.author, discord.Member):
            return

        # Muaf kanallarda hiçbir koruma katmanı çalışmaz.
        if await self.is_channel_whitelisted(message.guild.id, message.channel.id):
            return

        settings = await self.repo.get_settings(message.guild.id)
        if not settings.get("enabled", False):
            return

        if self._is_exempt(message.author):
            return

        content = (message.content or "").strip()
        if not content:
            return

        # 1) Bağlantı ve reklam koruması
        if settings.get("link_protection", True):
            for url in self.url_pattern.findall(content):
                control_url = (
                    url
                    if url.lower().startswith(("http://", "https://"))
                    else f"http://{url}"
                )
                is_bad, reason = await self.link_kontrol_et(
                    control_url,
                    message.guild.id,
                )
                if is_bad:
                    await self._ceza_uygula(
                        message,
                        "Bağlantı ve Reklam Koruması",
                        reason,
                        settings,
                    )
                    return

        # 2) Spam, flood, etiket ve hızlı yazma koruması
        if settings.get("spam_protection", True):
            max_mentions = max(1, int(settings.get("max_mentions", 5)))
            mention_count = len(message.mentions) + len(message.role_mentions)
            if message.mention_everyone:
                mention_count = max_mentions + 1

            if mention_count > max_mentions:
                await self._ceza_uygula(
                    message,
                    "Spam ve Hızlı Yazma Koruması",
                    f"Etiket sınırı aşıldı: {mention_count}/{max_mentions}",
                    settings,
                )
                return

            now = asyncio.get_running_loop().time()
            spam_interval = max(1, int(settings.get("spam_interval", 3)))
            spam_count = max(2, int(settings.get("spam_count", 4)))
            spam_key = (message.guild.id, message.author.id)

            timestamps = self.spam_cooldowns[spam_key]
            timestamps.append(now)
            self.spam_cooldowns[spam_key] = [
                timestamp
                for timestamp in timestamps
                if now - timestamp <= spam_interval
            ]

            if len(self.spam_cooldowns[spam_key]) >= spam_count:
                self.spam_cooldowns[spam_key].clear()
                await self._ceza_uygula(
                    message,
                    "Spam ve Hızlı Yazma Koruması",
                    (
                        f"{spam_interval} saniye içinde "
                        f"{spam_count} veya daha fazla mesaj"
                    ),
                    settings,
                )
                return

            repeat_state = self.mesaj_tekrarlari[spam_key]
            normalized_message = " ".join(content.casefold().split())
            repeat_window = 30.0

            if (
                repeat_state["son_mesaj"] == normalized_message
                and now - float(repeat_state["son_zaman"]) <= repeat_window
            ):
                repeat_state["tekrar_sayisi"] += 1
            else:
                repeat_state["son_mesaj"] = normalized_message
                repeat_state["tekrar_sayisi"] = 1

            repeat_state["son_zaman"] = now

            if int(repeat_state["tekrar_sayisi"]) >= 3:
                self.mesaj_tekrarlari.pop(spam_key, None)
                await self._ceza_uygula(
                    message,
                    "Spam ve Hızlı Yazma Koruması",
                    "Aynı mesaj kısa süre içinde 3 kez tekrarlandı",
                    settings,
                )
                return

        # 3) Büyük harf ve metin düzeni koruması
        if settings.get("caps_protection", True):
            max_lines = max(1, int(settings.get("max_lines", 6)))
            line_count = len(content.splitlines())

            if line_count > max_lines:
                await self._ceza_uygula(
                    message,
                    "Büyük Harf ve Metin Düzeni Koruması",
                    f"Satır sınırı aşıldı: {line_count}/{max_lines}",
                    settings,
                )
                return

            letters = [character for character in content if character.isalpha()]
            if len(letters) >= 8:
                uppercase_count = sum(
                    1 for character in letters if character.isupper()
                )
                uppercase_ratio = round((uppercase_count / len(letters)) * 100)
                caps_percent = max(
                    1,
                    min(100, int(settings.get("caps_percent", 70))),
                )

                if uppercase_ratio >= caps_percent:
                    await self._ceza_uygula(
                        message,
                        "Büyük Harf ve Metin Düzeni Koruması",
                        (
                            f"Büyük harf oranı %{uppercase_ratio}; "
                            f"izin verilen sınır %{caps_percent}"
                        ),
                        settings,
                    )
                    return

        # 4) Küfür ve yasaklı kelime koruması
        if settings.get("blacklist_protection", True):
            matched_word = self._blacklist_match(
                content,
                str(settings.get("custom_blacklist", "")),
            )
            if matched_word:
                await self._ceza_uygula(
                    message,
                    "Küfür ve Yasaklı Kelime Koruması",
                    f"Yasaklı ifade tespit edildi: {matched_word}",
                    settings,
                )
                return

    @app_commands.command(name="whitelist", description="Kanal ve domain whitelist yönetim panelini açar")
    @app_commands.guild_only()
    async def whitelist_cmd(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message(
                "Bu komut için yönetici yetkisi gerekiyor.",
                ephemeral=True,
            )

        embed = await self.build_whitelist_hub_embed(interaction.guild.id)
        view = WhitelistHubView(self, interaction.guild.id, interaction.user.id)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @app_commands.command(name="denetle", description="Bir linkin zararlı olup olmadığını kontrol eder")
    async def link_denetle(self, interaction: discord.Interaction, url: str):
        await interaction.response.defer()
        # /denetle, sunucunun whitelist kayıtlarından bağımsız çalışır.
        is_bad, reason = await self.link_kontrol_et(url)
        color = discord.Color.red() if is_bad else discord.Color.green()
        embed = discord.Embed(title="🔍 Link Denetleme Sonucu", color=color)
        embed.add_field(name="Link", value=url[:1000], inline=False)
        embed.add_field(name="Sonuç", value="❌ TEHLİKELİ" if is_bad else "✅ GÜVENLİ", inline=False)
        embed.add_field(name="Açıklama", value=reason, inline=False)
        await interaction.followup.send(embed=embed)

    async def build_whitelist_hub_embed(self, guild_id: int) -> discord.Embed:
        channels = await self.repo.get_channel_whitelist(guild_id)
        domains = await self.repo.get_whitelist(guild_id)

        embed = discord.Embed(
            title="🛡️ Tanzaku Whitelist Yönetimi",
            description=(
                "Koruma sisteminden muaf tutulacak **kanalları** ve izin verilen "
                "**domainleri** tek panelden yönetin."
            ),
            color=discord.Color.blue(),
        )
        embed.add_field(
            name="📁 Kanal Whitelist",
            value=f"Muaf kanal sayısı: **{len(channels)}**",
            inline=True,
        )
        embed.add_field(
            name="🔗 Domain Whitelist",
            value=f"İzin verilen domain sayısı: **{len(domains)}**",
            inline=True,
        )
        embed.set_footer(text="Yönetmek istediğiniz whitelist türünü aşağıdan seçin.")
        return embed

    async def build_whitelist_embed(self, guild_id: int) -> discord.Embed:
        whitelist = await self.repo.get_whitelist(guild_id)
        domain_list = "\n".join(f"• `{domain}`" for domain in sorted(whitelist))
        domains = domain_list[:3500] if domain_list else "Henüz domain eklenmedi."

        embed = discord.Embed(
            title="🔗 Domain Whitelist",
            description=(
                "Bu listedeki domainler ve onların alt domainleri link korumasından geçer.\n\n"
                f"{domains}"
            ),
            color=discord.Color.blue(),
        )
        embed.add_field(name="Toplam", value=str(len(whitelist)), inline=True)
        return embed


# ====================== WHITELIST ANA MENÜSÜ ======================
class WhitelistHubView(discord.ui.View):
    def __init__(self, cog: TanzakuKoruma, guild_id: int, owner_id: int):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = guild_id
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "❌ Bu paneli sadece komutu kullanan yönetici kullanabilir.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="📁 Kanal Whitelist", style=discord.ButtonStyle.primary, row=0)
    async def channel_whitelist(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = await self.cog.build_channel_whitelist_embed(self.guild_id)
        view = ChannelWhitelistMainView(self.cog, self.guild_id, self.owner_id)
        await interaction.response.edit_message(content=None, embed=embed, view=view)

    @discord.ui.button(label="🔗 Domain Whitelist", style=discord.ButtonStyle.secondary, row=0)
    async def domain_whitelist(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = await self.cog.build_whitelist_embed(self.guild_id)
        view = WhitelistManagementView(self.cog, self.guild_id, self.owner_id)
        await interaction.response.edit_message(content=None, embed=embed, view=view)


# ====================== KANAL WHITELIST VIEWS ======================
class ChannelWhitelistMainView(discord.ui.View):
    def __init__(self, cog: TanzakuKoruma, guild_id: int, owner_id: int):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = guild_id
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("❌ Bu paneli sadece komutu kullanan yönetici kullanabilir.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="➕ Kanal Ekle", style=discord.ButtonStyle.success, row=0)
    async def add_channel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = AddChannelWhitelistView(self.cog, self.guild_id, self.owner_id)
        await interaction.response.edit_message(content="Lütfen muaf tutulmasını istediğiniz kanalı seçin:", embed=None, view=view)

    @discord.ui.button(label="➖ Kanal Çıkar", style=discord.ButtonStyle.danger, row=0)
    async def remove_channel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        channels = await self.cog.repo.get_channel_whitelist(self.guild_id)
        if not channels:
            return await interaction.response.send_message("Muafiyet listesinde kayıtlı bir kanal bulunmuyor.", ephemeral=True)
        
        view = RemoveChannelWhitelistView(self.cog, self.guild_id, self.owner_id)
        await interaction.response.edit_message(content="Lütfen muafiyeti kaldırılacak kanalı seçin:", embed=None, view=view)

    @discord.ui.button(label="🗑️ Tümünü Temizle", style=discord.ButtonStyle.secondary, row=1)
    async def clear_all_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.repo.clear_channel_whitelist(self.guild_id)
        self.cog.channel_whitelist_cache[self.guild_id] = set()
        embed = await self.cog.build_channel_whitelist_embed(self.guild_id)
        await interaction.response.edit_message(content="✅ Tüm muaf kanallar temizlendi.", embed=embed, view=self)

    @discord.ui.button(label="◀️ Whitelist Ana Menüsü", style=discord.ButtonStyle.gray, row=1)
    async def back_to_main(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = await self.cog.build_whitelist_hub_embed(self.guild_id)
        view = WhitelistHubView(self.cog, self.guild_id, self.owner_id)
        await interaction.response.edit_message(content=None, embed=embed, view=view)


class AddChannelWhitelistSelect(discord.ui.ChannelSelect):
    def __init__(self, cog: TanzakuKoruma, guild_id: int):
        super().__init__(
            placeholder="Muaf tutulacak kanalı seçin...",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news, discord.ChannelType.voice, discord.ChannelType.stage_channel],
            min_values=1,
            max_values=1
        )
        self.cog = cog
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        selected_channel = self.values[0]
        await self.cog.repo.add_channel_to_whitelist(self.guild_id, selected_channel.id)

        # Önbelleği doğrudan veritabanındaki güncel kayıtlarla eşitle.
        self.cog.channel_whitelist_cache[self.guild_id] = (
            await self.cog.repo.get_channel_whitelist(self.guild_id)
        )

        embed = await self.cog.build_channel_whitelist_embed(self.guild_id)
        view = ChannelWhitelistMainView(self.cog, self.guild_id, interaction.user.id)
        await interaction.response.edit_message(content=f"✅ {selected_channel.mention} kanalı başarıyla muaf listesine eklendi.", embed=embed, view=view)


class AddChannelWhitelistView(discord.ui.View):
    def __init__(self, cog: TanzakuKoruma, guild_id: int, owner_id: int):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.cog = cog
        self.guild_id = guild_id
        self.add_item(AddChannelWhitelistSelect(cog, guild_id))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("❌ Bu paneli sadece komutu kullanan yönetici kullanabilir.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="◀️ İptal Et / Geri Dön", style=discord.ButtonStyle.danger, row=1)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = await self.cog.build_channel_whitelist_embed(self.guild_id)
        view = ChannelWhitelistMainView(self.cog, self.guild_id, self.owner_id)
        await interaction.response.edit_message(content=None, embed=embed, view=view)


class RemoveChannelWhitelistSelect(discord.ui.ChannelSelect):
    def __init__(self, cog: TanzakuKoruma, guild_id: int):
        super().__init__(
            placeholder="Muafiyeti kaldırılacak kanalı seçin...",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news, discord.ChannelType.voice, discord.ChannelType.stage_channel],
            min_values=1,
            max_values=1
        )
        self.cog = cog
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        selected_channel = self.values[0]
        success = await self.cog.repo.remove_channel_from_whitelist(self.guild_id, selected_channel.id)
        
        if self.guild_id in self.cog.channel_whitelist_cache:
            self.cog.channel_whitelist_cache[self.guild_id].discard(selected_channel.id)

        embed = await self.cog.build_channel_whitelist_embed(self.guild_id)
        view = ChannelWhitelistMainView(self.cog, self.guild_id, interaction.user.id)
        
        if success:
            msg = f"✅ {selected_channel.mention} kanalının muafiyeti kaldırıldı."
        else:
            msg = f"❌ {selected_channel.mention} kanalı zaten muaf kanallar listesinde bulunmuyordu."
            
        await interaction.response.edit_message(content=msg, embed=embed, view=view)


class RemoveChannelWhitelistView(discord.ui.View):
    def __init__(self, cog: TanzakuKoruma, guild_id: int, owner_id: int):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.cog = cog
        self.guild_id = guild_id
        self.add_item(RemoveChannelWhitelistSelect(cog, guild_id))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("❌ Bu paneli sadece komutu kullanan yönetici kullanabilir.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="◀️ İptal Et / Geri Dön", style=discord.ButtonStyle.danger, row=1)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = await self.cog.build_channel_whitelist_embed(self.guild_id)
        view = ChannelWhitelistMainView(self.cog, self.guild_id, self.owner_id)
        await interaction.response.edit_message(content=None, embed=embed, view=view)


# ====================== DOMAIN WHITELIST VIEWS ======================
class WhitelistManagementView(discord.ui.View):
    def __init__(self, cog: TanzakuKoruma, guild_id: int, owner_id: int):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = guild_id
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("❌ Bu paneli sadece komutu kullanan yönetici kullanabilir.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="➕ Ekle", style=discord.ButtonStyle.primary, row=0)
    async def add(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(WhitelistAddModal(self.cog, self.guild_id))

    @discord.ui.button(label="➖ Çıkar", style=discord.ButtonStyle.danger, row=0)
    async def remove(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(WhitelistRemoveModal(self.cog, self.guild_id))

    @discord.ui.button(label="🗑️ Temizle", style=discord.ButtonStyle.gray, row=0)
    async def clear(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.repo.clear_whitelist(self.guild_id)
        embed = await self.cog.build_whitelist_embed(self.guild_id)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🔄 Yenile", style=discord.ButtonStyle.secondary, row=1)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = await self.cog.build_whitelist_embed(self.guild_id)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="◀️ Whitelist Ana Menüsü", style=discord.ButtonStyle.secondary, row=1)
    async def back_to_hub(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = await self.cog.build_whitelist_hub_embed(self.guild_id)
        view = WhitelistHubView(self.cog, self.guild_id, self.owner_id)
        await interaction.response.edit_message(content=None, embed=embed, view=view)


class WhitelistAddModal(discord.ui.Modal, title="Whitelist'e Domain Ekle"):
    domain = discord.ui.TextInput(label="Domain", placeholder="example.com", required=True)

    def __init__(self, cog, guild_id):
        super().__init__()
        self.cog = cog
        self.guild_id = guild_id

    async def on_submit(self, interaction: discord.Interaction):
        success = await self.cog.repo.add_to_whitelist(self.guild_id, self.domain.value)
        msg = "✅ Domain eklendi." if success else "❌ Domain geçersiz veya zaten mevcut."
        embed = await self.cog.build_whitelist_embed(self.guild_id)
        view = WhitelistManagementView(self.cog, self.guild_id, interaction.user.id)
        await interaction.response.edit_message(content=msg, embed=embed, view=view)


class WhitelistRemoveModal(discord.ui.Modal, title="Whitelist'ten Çıkar"):
    domain = discord.ui.TextInput(label="Domain", placeholder="example.com", required=True)

    def __init__(self, cog, guild_id):
        super().__init__()
        self.cog = cog
        self.guild_id = guild_id

    async def on_submit(self, interaction: discord.Interaction):
        success = await self.cog.repo.remove_from_whitelist(self.guild_id, self.domain.value)
        msg = "✅ Domain çıkarıldı." if success else "❌ Domain listede bulunamadı."
        embed = await self.cog.build_whitelist_embed(self.guild_id)
        view = WhitelistManagementView(self.cog, self.guild_id, interaction.user.id)
        await interaction.response.edit_message(content=msg, embed=embed, view=view)


# ====================== KANAL SEÇİM SÜRECİ (LOG SEÇİCİ) ======================
class LogChannelSelect(discord.ui.ChannelSelect):
    def __init__(
        self,
        cog: TanzakuKoruma,
        guild_id: int,
        owner_id: int,
    ) -> None:
        super().__init__(
            placeholder="Logların gönderileceği metin kanalını seçin...",
            channel_types=[discord.ChannelType.text],
            min_values=1,
            max_values=1,
        )
        self.cog = cog
        self.guild_id = guild_id
        self.owner_id = owner_id

    async def callback(self, interaction: discord.Interaction) -> None:
        selected_channel = self.values[0]
        await self.cog.repo.update_setting(
            self.guild_id,
            log_channel_id=selected_channel.id,
        )

        settings = await self.cog.repo.get_settings(self.guild_id)
        embed = await self.cog.build_setup_embed(
            self.guild_id,
            settings=settings,
        )
        view = KorumaSetupView(
            self.cog,
            self.guild_id,
            self.owner_id,
            settings,
        )
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=view,
        )


class LogChannelSelectView(discord.ui.View):
    def __init__(
        self,
        cog: TanzakuKoruma,
        guild_id: int,
        owner_id: int,
    ) -> None:
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.cog = cog
        self.guild_id = guild_id
        self.add_item(
            LogChannelSelect(
                cog,
                guild_id,
                owner_id,
            )
        )

    async def interaction_check(
        self,
        interaction: discord.Interaction,
    ) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "❌ Bu paneli sadece paneli açan yönetici kullanabilir.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(
        label="⬅️ Koruma Paneline Dön",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def cancel(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        settings = await self.cog.repo.get_settings(self.guild_id)
        embed = await self.cog.build_setup_embed(
            self.guild_id,
            settings=settings,
        )
        view = KorumaSetupView(
            self.cog,
            self.guild_id,
            self.owner_id,
            settings,
        )
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=view,
        )


# ====================== ANA KORUMA KONTROL PANELİ ======================
class KorumaSetupView(discord.ui.View):
    def __init__(
        self,
        cog: TanzakuKoruma,
        guild_id: int,
        owner_id: int,
        settings: dict,
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = guild_id
        self.owner_id = owner_id
        self.settings = settings

        system_enabled = bool(settings.get("enabled", False))
        self.toggle_system.label = (
            "🔴 Sistemi Kapat"
            if system_enabled
            else "🟢 Sistemi Aç"
        )
        self.toggle_system.style = (
            discord.ButtonStyle.danger
            if system_enabled
            else discord.ButtonStyle.success
        )

        self._configure_layer_button(
            self.toggle_link,
            bool(settings.get("link_protection", True)),
            "Bağlantı",
        )
        self._configure_layer_button(
            self.toggle_spam,
            bool(settings.get("spam_protection", True)),
            "Spam",
        )
        self._configure_layer_button(
            self.toggle_caps,
            bool(settings.get("caps_protection", True)),
            "Metin Düzeni",
        )
        self._configure_layer_button(
            self.toggle_blacklist,
            bool(settings.get("blacklist_protection", True)),
            "Yasaklı Kelime",
        )

    @staticmethod
    def _configure_layer_button(
        button: discord.ui.Button,
        enabled: bool,
        label: str,
    ) -> None:
        button.label = f"{'✅' if enabled else '❌'} {label}"
        button.style = (
            discord.ButtonStyle.success
            if enabled
            else discord.ButtonStyle.secondary
        )

    async def interaction_check(
        self,
        interaction: discord.Interaction,
    ) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "❌ Bu paneli sadece paneli açan yönetici kullanabilir.",
                ephemeral=True,
            )
            return False
        return True

    async def _render(
        self,
        interaction: discord.Interaction,
        *,
        content: str | None = None,
    ) -> None:
        settings = await self.cog.repo.get_settings(self.guild_id)
        embed = await self.cog.build_setup_embed(
            self.guild_id,
            settings=settings,
        )
        view = KorumaSetupView(
            self.cog,
            self.guild_id,
            self.owner_id,
            settings,
        )
        await interaction.response.edit_message(
            content=content,
            embed=embed,
            view=view,
        )

    # 1. sıra: ana sistem yönetimi
    @discord.ui.button(
        label="Sistem",
        style=discord.ButtonStyle.secondary,
        row=0,
    )
    async def toggle_system(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        current = bool(
            (await self.cog.repo.get_settings(self.guild_id)).get(
                "enabled",
                False,
            )
        )

        if not current:
            settings = await self.cog.repo.get_settings(self.guild_id)
            if not settings.get("log_channel_id"):
                await interaction.response.send_message(
                    "⚠️ Sistemi açmadan önce bir log kanalı seçmelisiniz.",
                    ephemeral=True,
                )
                return

        await self.cog.repo.update_setting(
            self.guild_id,
            enabled=not current,
        )
        await self._render(interaction)

    @discord.ui.button(
        label="📁 Log Kanalı",
        style=discord.ButtonStyle.primary,
        row=0,
    )
    async def log_channel(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        select_view = LogChannelSelectView(
            self.cog,
            self.guild_id,
            self.owner_id,
        )
        await interaction.response.edit_message(
            content="Logların gönderileceği metin kanalını seçin:",
            embed=None,
            view=select_view,
        )

    @discord.ui.button(
        label="🔄 Yenile",
        style=discord.ButtonStyle.secondary,
        row=0,
    )
    async def refresh(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self._render(interaction)

    @discord.ui.button(
        label="⬅️ Geri Dön",
        style=discord.ButtonStyle.secondary,
        row=0,
    )
    async def back_to_main(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await go_back_to_main_setup(interaction)

    # 2. sıra: koruma katmanları
    @discord.ui.button(
        label="Bağlantı",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def toggle_link(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        settings = await self.cog.repo.get_settings(self.guild_id)
        await self.cog.repo.update_setting(
            self.guild_id,
            link_protection=not bool(
                settings.get("link_protection", True)
            ),
        )
        await self._render(interaction)

    @discord.ui.button(
        label="Spam",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def toggle_spam(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        settings = await self.cog.repo.get_settings(self.guild_id)
        await self.cog.repo.update_setting(
            self.guild_id,
            spam_protection=not bool(
                settings.get("spam_protection", True)
            ),
        )
        await self._render(interaction)

    @discord.ui.button(
        label="Metin Düzeni",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def toggle_caps(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        settings = await self.cog.repo.get_settings(self.guild_id)
        await self.cog.repo.update_setting(
            self.guild_id,
            caps_protection=not bool(
                settings.get("caps_protection", True)
            ),
        )
        await self._render(interaction)

    @discord.ui.button(
        label="Yasaklı Kelime",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def toggle_blacklist(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        settings = await self.cog.repo.get_settings(self.guild_id)
        await self.cog.repo.update_setting(
            self.guild_id,
            blacklist_protection=not bool(
                settings.get("blacklist_protection", True)
            ),
        )
        await self._render(interaction)


async def open_koruma_setup_panel(
    interaction: discord.Interaction,
) -> None:
    """Merkezi kurulum menüsünden koruma kontrol panelini açar."""
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "❌ Koruma paneli yalnızca sunucuda kullanılabilir.",
            ephemeral=True,
        )
        return

    cog = interaction.client.get_cog("TanzakuKoruma")
    if not isinstance(cog, TanzakuKoruma):
        await interaction.response.send_message(
            "❌ Koruma sistemi yüklü değil.",
            ephemeral=True,
        )
        return

    settings = await cog.repo.get_settings(guild.id)
    embed = await cog.build_setup_embed(
        guild.id,
        settings=settings,
    )
    view = KorumaSetupView(
        cog,
        guild.id,
        interaction.user.id,
        settings,
    )

    if interaction.response.is_done():
        await interaction.followup.send(
            embed=embed,
            view=view,
            ephemeral=True,
        )
    else:
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=view,
        )


async def setup(bot: commands.Bot) -> None:
    dsn = getattr(bot, "postgres_dsn", None)
    if not dsn:
        raise RuntimeError("postgres_dsn bot üzerinde tanımlı değil!")

    cog = TanzakuKoruma(bot, dsn)
    await cog.repo.initialize()
    await bot.add_cog(cog)