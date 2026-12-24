from __future__ import annotations

import asyncio
import logging
import math
import os
import random
import uuid
from datetime import datetime, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks
from pymongo import MongoClient

logger = logging.getLogger(__name__)

# Fuseau horaire par défaut pour l'interprétation des dates saisies dans la modale
DEFAULT_TZ = ZoneInfo("Europe/Brussels")


def _parse_datetime(raw: str, tz: ZoneInfo = DEFAULT_TZ) -> datetime:
    """Parse une date/heure au format 'JJ/MM/AAAA HH:MM' (ou ISO) en datetime aware UTC."""
    cleaned = raw.strip()
    formats = ("%d/%m/%Y %H:%M", "%d/%m/%Y %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M")
    dt: Optional[datetime] = None
    for fmt in formats:
        try:
            dt = datetime.strptime(cleaned, fmt)
            break
        except ValueError:
            continue

    if dt is None:
        dt = datetime.fromisoformat(cleaned)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc)


def _format_remaining(end_utc: datetime, now_utc: datetime, tz: ZoneInfo = DEFAULT_TZ) -> str:
    """Retourne 'Xj (JJ/MM/AAAA HH:MM)'."""
    local_end = end_utc.astimezone(tz)
    exact = local_end.strftime("%d/%m/%Y %H:%M")
    delta_seconds = (end_utc - now_utc).total_seconds()
    if delta_seconds <= 0:
        return f"0 jour ({exact})"
    days = math.ceil(delta_seconds / 86400)
    unit = "jour" if days == 1 else "jours"
    return f"{days} {unit} ({exact})"


def build_giveaway_embed(
    data: dict[str, Any],
    *,
    ended: bool = False,
    cancelled: bool = False,
) -> discord.Embed:
    """Construit l'embed du giveaway selon son état."""
    now_utc = datetime.now(timezone.utc)
    end_utc = datetime.fromisoformat(data["end_at"])
    participants: list[int] = data.get("participants", [])
    winners: list[int] = data.get("winners", [])

    if cancelled:
        color = discord.Color.red()
        title = f"🚫 Giveaway annulé — {data['prize']}"
    elif ended:
        color = discord.Color.dark_grey()
        title = f"🎉 Giveaway terminé — {data['prize']}"
    else:
        color = discord.Color.blurple()
        title = f"🎉 Giveaway — {data['prize']}"

    lines: list[str] = [f"**Prix :** {data['prize']}"]
    if data.get("description"):
        lines.append(f"**Description :** {data['description']}")

    lines.append("")
    if cancelled:
        lines.append("**Statut :** Annulé")
    elif ended:
        lines.append(f"**Fin :** ({end_utc.astimezone(DEFAULT_TZ).strftime('%d/%m/%Y %H:%M')})")
    else:
        lines.append(f"**Temps restant :** {_format_remaining(end_utc, now_utc)}")

    lines.append(f"**Hôte :** <@{data['host_id']}>")
    lines.append(f"**Entrées (participants) :** {len(participants)}")
    lines.append(f"**Nombre de gagnants :** {data['winner_count']}")

    if ended and not cancelled:
        if winners:
            mentions = ", ".join(f"<@{uid}>" for uid in winners)
            lines.append(f"**Gagnant(s) :** {mentions}")
        else:
            lines.append("**Gagnant(s) :** Aucun participant")

    embed = discord.Embed(
        title=title,
        description="\n".join(lines),
        color=color,
        timestamp=end_utc if ended else None,
    )
    embed.set_footer(text=f"ID: {data['id']}")
    return embed


class GiveawayView(discord.ui.View):
    """Vue persistante contenant le bouton Participer / Quitter."""

    def __init__(self, cog: GiveawayCog, giveaway_id: str, *, disabled: bool = False) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.giveaway_id = giveaway_id

        button = discord.ui.Button(
            label="Participer / Quitter",
            style=discord.ButtonStyle.green,
            emoji="🎟️",
            custom_id=f"giveaway_toggle:{giveaway_id}",
            disabled=disabled,
        )
        button.callback = self._toggle_callback  # type: ignore[method-assign]
        self.add_item(button)

    async def _toggle_callback(self, interaction: discord.Interaction) -> None:
        data = self.cog.giveaways_collection.find_one({"id": self.giveaway_id})
        if not data or data.get("status") != "active":
            await interaction.response.send_message(
                "Ce giveaway n'est plus actif.",
                ephemeral=True,
            )
            return

        user_id = interaction.user.id
        participants: list[int] = data.get("participants", [])

        if user_id in participants:
            updated = self.cog.giveaways_collection.find_one_and_update(
                {"id": self.giveaway_id, "status": "active"},
                {"$pull": {"participants": user_id}},
                return_document=True,
            )
            action_msg = "Tu as quitté le giveaway."
        else:
            updated = self.cog.giveaways_collection.find_one_and_update(
                {"id": self.giveaway_id, "status": "active"},
                {"$addToSet": {"participants": user_id}},
                return_document=True,
            )
            action_msg = "Tu participes maintenant au giveaway !"

        if not updated:
            await interaction.response.send_message(
                "Ce giveaway vient de se terminer.",
                ephemeral=True,
            )
            return

        await self.cog.refresh_giveaway_message(updated)
        await interaction.response.send_message(action_msg, ephemeral=True)


class GiveawayModal(discord.ui.Modal):
    """Modale de création ou d'édition d'un giveaway."""

    def __init__(
        self,
        cog: GiveawayCog,
        *,
        existing: Optional[dict[str, Any]] = None,
    ) -> None:
        is_edit = existing is not None
        super().__init__(title="Modifier un giveaway" if is_edit else "Créer un giveaway")
        self.cog = cog
        self.existing = existing

        default_prize = existing["prize"] if existing else ""
        default_winners = str(existing["winner_count"]) if existing else "1"
        default_desc = (existing.get("description") or "") if existing else ""
        if existing:
            end_local = datetime.fromisoformat(existing["end_at"]).astimezone(DEFAULT_TZ)
            default_end = end_local.strftime("%d/%m/%Y %H:%M")
        else:
            default_end = ""

        self.prize_input = discord.ui.TextInput(
            label="Prix",
            placeholder="Ex: Nitro, clé jeu, rôle VIP...",
            default=default_prize,
            max_length=120,
            required=True,
        )
        self.end_input = discord.ui.TextInput(
            label="Date et heure de fin (JJ/MM/AAAA HH:MM)",
            placeholder="Ex: 31/12/2026 20:00",
            default=default_end,
            max_length=32,
            required=True,
        )
        self.winners_input = discord.ui.TextInput(
            label="Nombre de gagnants",
            placeholder="Ex: 1",
            default=default_winners,
            max_length=3,
            required=True,
        )
        self.description_input = discord.ui.TextInput(
            label="Description (optionnel)",
            style=discord.TextStyle.paragraph,
            placeholder="Conditions, détails...",
            default=default_desc,
            max_length=600,
            required=False,
        )

        self.add_item(self.prize_input)
        self.add_item(self.end_input)
        self.add_item(self.winners_input)
        self.add_item(self.description_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        prize = self.prize_input.value.strip()
        description = self.description_input.value.strip() or None

        try:
            winner_count = int(self.winners_input.value.strip())
            if winner_count < 1:
                raise ValueError
        except ValueError:
            await interaction.response.send_message(
                "Le nombre de gagnants doit être un entier supérieur ou égal à 1.",
                ephemeral=True,
            )
            return

        try:
            end_utc = _parse_datetime(self.end_input.value)
        except Exception:
            await interaction.response.send_message(
                "Format de date/heure invalide. Utilise `JJ/MM/AAAA HH:MM` (ex: `31/12/2026 20:00`).",
                ephemeral=True,
            )
            return

        now_utc = datetime.now(timezone.utc)
        if end_utc <= now_utc:
            await interaction.response.send_message(
                "La date et l'heure de fin doivent être dans le futur.",
                ephemeral=True,
            )
            return

        if interaction.channel is None or interaction.guild is None:
            await interaction.response.send_message(
                "Commande utilisable uniquement dans un salon de serveur.",
                ephemeral=True,
            )
            return

        # Édition d'un giveaway existant
        if self.existing is not None:
            gid = self.existing["id"]
            updated = self.cog.giveaways_collection.find_one_and_update(
                {"id": gid, "status": "active"},
                {
                    "$set": {
                        "prize": prize,
                        "description": description,
                        "winner_count": winner_count,
                        "end_at": end_utc.isoformat(),
                    }
                },
                return_document=True,
            )
            if not updated:
                await interaction.response.send_message(
                    "Ce giveaway n'est plus actif.",
                    ephemeral=True,
                )
                return

            await self.cog.refresh_giveaway_message(updated)
            await interaction.response.send_message(
                f"Giveaway `{gid}` mis à jour.",
                ephemeral=True,
            )
            return

        # Création d'un nouveau giveaway
        giveaway_id = uuid.uuid4().hex[:8]
        data: dict[str, Any] = {
            "id": giveaway_id,
            "guild_id": interaction.guild.id,
            "channel_id": interaction.channel.id,
            "message_id": None,
            "host_id": interaction.user.id,
            "prize": prize,
            "description": description,
            "winner_count": winner_count,
            "end_at": end_utc.isoformat(),
            "participants": [],
            "winners": [],
            "status": "active",
            "created_at": now_utc.isoformat(),
        }

        embed = build_giveaway_embed(data)
        view = GiveawayView(self.cog, giveaway_id, disabled=False)

        msg = await interaction.channel.send(embed=embed, view=view)
        data["message_id"] = msg.id
        self.cog.giveaways_collection.insert_one(data)
        self.cog.bot.add_view(view, message_id=msg.id)

        await interaction.response.send_message(
            f"Giveaway créé (ID: `{giveaway_id}`).",
            ephemeral=True,
        )


class GiveawayCog(commands.Cog):
    """Gestion complète des giveaways avec MongoDB, modale, bouton toggle et tirage auto."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

        # Connexion MongoDB alignée sur XPSystem
        self.mongo_uri = os.getenv("MONGO_URI")
        if not self.mongo_uri:
            logger.error("Cog 'GiveawayCog': URI MongoDB non configurée.")
            raise ValueError("La variable d'environnement MONGO_URI est obligatoire.")

        self.client = MongoClient(self.mongo_uri)
        self.db = self.client["askar_bot"]
        self.giveaways_collection = self.db["giveaways"]
        self.giveaways_collection.create_index("id", unique=True)
        self.giveaways_collection.create_index([("status", 1), ("guild_id", 1)])

        self._locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, giveaway_id: str) -> asyncio.Lock:
        lock = self._locks.get(giveaway_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[giveaway_id] = lock
        return lock

    async def cog_load(self) -> None:
        """Réenregistre les vues persistantes et démarre la boucle de vérification."""
        active_giveaways = self.giveaways_collection.find({"status": "active"})
        for data in active_giveaways:
            message_id = data.get("message_id")
            if message_id:
                view = GiveawayView(self, data["id"], disabled=False)
                self.bot.add_view(view, message_id=int(message_id))

        if not self.check_giveaways.is_running():
            self.check_giveaways.start()

    def cog_unload(self) -> None:
        """Arrête proprement la tâche et ferme le client MongoDB."""
        if self.check_giveaways.is_running():
            self.check_giveaways.cancel()
        self.client.close()

    async def _fetch_giveaway_message(self, data: dict[str, Any]) -> Optional[discord.Message]:
        channel = self.bot.get_channel(int(data["channel_id"]))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(data["channel_id"]))
            except Exception:
                return None
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return None
        message_id = data.get("message_id")
        if not message_id:
            return None
        try:
            return await channel.fetch_message(int(message_id))
        except Exception:
            return None

    async def refresh_giveaway_message(self, data: dict[str, Any]) -> None:
        async with self._get_lock(data["id"]):
            msg = await self._fetch_giveaway_message(data)
            if msg is None:
                return
            status = data.get("status", "active")
            ended = status == "ended"
            cancelled = status == "cancelled"
            embed = build_giveaway_embed(data, ended=ended, cancelled=cancelled)
            view = GiveawayView(self, data["id"], disabled=(ended or cancelled))
            await msg.edit(embed=embed, view=view)

    async def finish_giveaway(self, giveaway_id: str) -> bool:
        """Verrouille atomiquement le giveaway, tire au sort et annonce les gagnants."""
        async with self._get_lock(giveaway_id):
            claimed = self.giveaways_collection.find_one_and_update(
                {"id": giveaway_id, "status": "active"},
                {"$set": {"status": "ending"}},
                return_document=True,
            )
            if not claimed:
                return False

            participants: list[int] = list(dict.fromkeys(claimed.get("participants", [])))
            winner_count = int(claimed["winner_count"])
            winners = random.sample(participants, k=min(winner_count, len(participants))) if participants else []

            finished = self.giveaways_collection.find_one_and_update(
                {"id": giveaway_id},
                {
                    "$set": {
                        "status": "ended",
                        "winners": winners,
                        "ended_at": datetime.now(timezone.utc).isoformat(),
                    }
                },
                return_document=True,
            ) or claimed

            msg = await self._fetch_giveaway_message(finished)
            if msg is not None:
                embed = build_giveaway_embed(finished, ended=True)
                view = GiveawayView(self, giveaway_id, disabled=True)
                await msg.edit(embed=embed, view=view)

                if winners:
                    mentions = ", ".join(f"<@{uid}>" for uid in winners)
                    await msg.reply(
                        f"🎉 Félicitations à {mentions} pour **{finished['prize']}** !",
                        allowed_mentions=discord.AllowedMentions(users=True),
                    )
                else:
                    await msg.reply(
                        f"Le giveaway **{finished['prize']}** est terminé, mais il n'y avait aucun participant."
                    )

            # Log optionnel via LogCore
            log_core = self.bot.get_cog("LogCore")
            guild = self.bot.get_guild(int(finished["guild_id"]))
            if log_core and guild:
                winners_txt = ", ".join(f"<@{uid}>" for uid in winners) if winners else "Aucun"
                log_embed = discord.Embed(
                    title="🎉 Giveaway terminé",
                    description=f"**Prix :** {finished['prize']}\n**Gagnant(s) :** {winners_txt}",
                    color=discord.Color.gold(),
                )
                await log_core.send_log(guild, "server", log_embed)

            return True

    @tasks.loop(seconds=15)
    async def check_giveaways(self) -> None:
        now_utc = datetime.now(timezone.utc)
        due_giveaways = list(self.giveaways_collection.find({"status": "active"}))
        for data in due_giveaways:
            end_utc = datetime.fromisoformat(data["end_at"])
            if now_utc >= end_utc:
                try:
                    await self.finish_giveaway(data["id"])
                except Exception:
                    logger.exception("Erreur lors de la clôture du giveaway %s", data["id"])

    @check_giveaways.before_loop
    async def before_check_giveaways(self) -> None:
        await self.bot.wait_until_ready()

    async def _giveaway_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        query: dict[str, Any] = {"status": "active"}
        if interaction.guild:
            query["guild_id"] = interaction.guild.id

        choices: list[app_commands.Choice[str]] = []
        for data in self.giveaways_collection.find(query).limit(100):
            gid = data["id"]
            label = f"{data['prize']} ({gid})"
            if current.lower() in label.lower():
                choices.append(app_commands.Choice(name=label[:100], value=gid))
        return choices[:25]

    giveaway_group = app_commands.Group(name="giveaway", description="Gérer les giveaways")

    @giveaway_group.command(name="create", description="Ouvre la modale pour créer un giveaway.")
    @app_commands.guild_only()
    async def create(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(GiveawayModal(self))

    @giveaway_group.command(name="list", description="Affiche la liste des giveaways en cours.")
    @app_commands.guild_only()
    async def list_active(self, interaction: discord.Interaction) -> None:
        guild_id = interaction.guild.id if interaction.guild else None
        actives = list(
            self.giveaways_collection.find({"status": "active", "guild_id": guild_id})
        )
        if not actives:
            await interaction.response.send_message("Aucun giveaway en cours.", ephemeral=True)
            return

        now_utc = datetime.now(timezone.utc)
        lines = []
        for d in actives:
            end_utc = datetime.fromisoformat(d["end_at"])
            lines.append(
                f"• **`{d['id']}`** — **{d['prize']}** (<#{d['channel_id']}>) — "
                f"{len(d.get('participants', []))} entré(s) — {_format_remaining(end_utc, now_utc)}"
            )

        embed = discord.Embed(
            title="Giveaways en cours",
            description="\n".join(lines),
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @giveaway_group.command(name="edit", description="Modifie un giveaway en cours.")
    @app_commands.guild_only()
    @app_commands.autocomplete(giveaway_id=_giveaway_autocomplete)
    async def edit(self, interaction: discord.Interaction, giveaway_id: str) -> None:
        data = self.giveaways_collection.find_one({"id": giveaway_id, "status": "active"})
        if not data:
            await interaction.response.send_message("Giveaway introuvable ou déjà terminé.", ephemeral=True)
            return
        await interaction.response.send_modal(GiveawayModal(self, existing=data))

    @giveaway_group.command(name="end", description="Termine un giveaway en cours plus tôt et tire au sort.")
    @app_commands.guild_only()
    @app_commands.autocomplete(giveaway_id=_giveaway_autocomplete)
    async def end_early(self, interaction: discord.Interaction, giveaway_id: str) -> None:
        data = self.giveaways_collection.find_one({"id": giveaway_id, "status": "active"})
        if not data:
            await interaction.response.send_message("Giveaway introuvable ou déjà terminé.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        done = await self.finish_giveaway(giveaway_id)
        if done:
            await interaction.followup.send(f"Giveaway `{giveaway_id}` terminé et tirage effectué.", ephemeral=True)
        else:
            await interaction.followup.send(f"Giveaway `{giveaway_id}` déjà en cours de clôture.", ephemeral=True)

    @giveaway_group.command(name="cancel", description="Annule et supprime un giveaway en cours.")
    @app_commands.guild_only()
    @app_commands.autocomplete(giveaway_id=_giveaway_autocomplete)
    async def cancel(self, interaction: discord.Interaction, giveaway_id: str) -> None:
        data = self.giveaways_collection.find_one_and_update(
            {"id": giveaway_id, "status": "active"},
            {"$set": {"status": "cancelled", "cancelled_at": datetime.now(timezone.utc).isoformat()}},
            return_document=True,
        )
        if not data:
            await interaction.response.send_message("Giveaway introuvable ou déjà terminé.", ephemeral=True)
            return

        msg = await self._fetch_giveaway_message(data)
        if msg is not None:
            try:
                await msg.delete()
            except Exception:
                await self.refresh_giveaway_message(data)

        await interaction.response.send_message(f"Giveaway `{giveaway_id}` annulé.", ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(GiveawayCog(bot))