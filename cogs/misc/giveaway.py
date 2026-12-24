from __future__ import annotations

import asyncio
import logging
import os
import random
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks
from pymongo import MongoClient

logger = logging.getLogger(__name__)

DEFAULT_TZ = ZoneInfo("Europe/Brussels")


def _format_discord_timestamp(end_utc: datetime) -> str:
    """Retourne le timestamp dynamique Discord (@time relatif + date/heure complète)."""
    ts = int(end_utc.timestamp())
    return f"<t:{ts}:R> (<t:{ts}:f>)"


def build_giveaway_embed(
    data: dict[str, Any],
    *,
    ended: bool = False,
    cancelled: bool = False,
) -> discord.Embed:
    """Construit l'embed du giveaway selon son état."""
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
        ts = int(end_utc.timestamp())
        lines.append(f"**Fin :** <t:{ts}:f> (<t:{ts}:R>)")
    else:
        lines.append(f"**Temps restant :** {_format_discord_timestamp(end_utc)}")

    lines.append(f"**Hôte :** <@{data['host_id']}>")
    lines.append(f"**Participants :** {len(participants)}")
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

FR_DAYS = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"]


class DateTimePickerView(discord.ui.View):
    """Interface de sélection de date (7 jours par page, en français) + heure."""

    def __init__(
        self,
        cog: GiveawayCog,
        *,
        prize: str,
        winner_count: int,
        description: Optional[str],
        channel: discord.abc.Messageable,
        guild: discord.Guild,
        host: discord.abc.User,
        existing: Optional[dict[str, Any]] = None,
        day_offset: int = 0,
        selected_date: Optional[date] = None,
        selected_hour: int = 20,
        selected_minute: int = 0,
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.prize = prize
        self.winner_count = winner_count
        self.description = description
        self.channel = channel
        self.guild = guild
        self.host = host
        self.existing = existing
        self.day_offset = max(0, day_offset)

        today_local = datetime.now(DEFAULT_TZ).date()
        self.selected_date = selected_date or (today_local + timedelta(days=self.day_offset))
        self.selected_hour = selected_hour
        self.selected_minute = selected_minute

        self._rebuild_components()

    def _format_day_label(self, d: date, today_local: date) -> str:
        """Formate un jour en français sans dépendre de la locale du système."""
        day_name = FR_DAYS[d.weekday()]
        if d == today_local:
            return f"Aujourd'hui ({day_name} {d.strftime('%d/%m')})"
        if d == today_local + timedelta(days=1):
            return f"Demain ({day_name} {d.strftime('%d/%m')})"
        return f"{day_name} {d.strftime('%d/%m/%Y')}"

    def _rebuild_components(self) -> None:
        self.clear_items()

        today_local = datetime.now(DEFAULT_TZ).date()
        start_day = today_local + timedelta(days=self.day_offset)

        # 1) Sélecteur de date (7 jours = 1 semaine)
        date_options: list[discord.SelectOption] = []
        for i in range(7):
            d = start_day + timedelta(days=i)
            date_options.append(
                discord.SelectOption(
                    label=self._format_day_label(d, today_local)[:100],
                    value=d.isoformat(),
                    default=(d == self.selected_date),
                )
            )

        date_select = discord.ui.Select(
            placeholder=f"Choisir une date (semaine du {start_day.strftime('%d/%m')})",
            options=date_options,
            row=0,
        )
        date_select.callback = self._on_date_select  # type: ignore[method-assign]
        self.add_item(date_select)

        # 2) Sélecteur d'heure (00h à 23h)
        hour_options = [
            discord.SelectOption(
                label=f"{h:02d}h",
                value=str(h),
                default=(h == self.selected_hour),
            )
            for h in range(24)
        ]
        hour_select = discord.ui.Select(
            placeholder="Choisir l'heure",
            options=hour_options,
            row=1,
        )
        hour_select.callback = self._on_hour_select  # type: ignore[method-assign]
        self.add_item(hour_select)

        # 3) Sélecteur de minutes (par pas de 5 min)
        minute_options = [
            discord.SelectOption(
                label=f"{m:02d} min",
                value=str(m),
                default=(m == self.selected_minute),
            )
            for m in range(0, 60, 5)
        ]
        minute_select = discord.ui.Select(
            placeholder="Choisir les minutes",
            options=minute_options,
            row=2,
        )
        minute_select.callback = self._on_minute_select  # type: ignore[method-assign]
        self.add_item(minute_select)

        # 4) Boutons : Annuler (1er), Semaine -, Semaine +, Valider
        cancel_btn = discord.ui.Button(
            label="Annuler",
            style=discord.ButtonStyle.danger,
            emoji="✖️",
            row=3,
        )
        cancel_btn.callback = self._on_cancel  # type: ignore[method-assign]
        self.add_item(cancel_btn)

        prev_btn = discord.ui.Button(
            label="Semaine -",
            style=discord.ButtonStyle.secondary,
            disabled=(self.day_offset <= 0),
            row=3,
        )
        prev_btn.callback = self._on_prev_week  # type: ignore[method-assign]
        self.add_item(prev_btn)

        next_btn = discord.ui.Button(
            label="Semaine +",
            style=discord.ButtonStyle.secondary,
            row=3,
        )
        next_btn.callback = self._on_next_week  # type: ignore[method-assign]
        self.add_item(next_btn)

        confirm_label = "Enregistrer la modification" if self.existing else "Valider et publier"
        confirm_btn = discord.ui.Button(
            label=confirm_label,
            style=discord.ButtonStyle.success,
            emoji="✅",
            row=3,
        )
        confirm_btn.callback = self._on_confirm  # type: ignore[method-assign]
        self.add_item(confirm_btn)

    def _summary_text(self) -> str:
        dt_local = datetime.combine(
            self.selected_date,
            time(hour=self.selected_hour, minute=self.selected_minute),
            tzinfo=DEFAULT_TZ,
        )
        ts = int(dt_local.astimezone(timezone.utc).timestamp())
        return (
            f"**Prix :** {self.prize}\n"
            f"**Gagnants :** {self.winner_count}\n"
            f"**Date & heure sélectionnées :** <t:{ts}:f> (<t:{ts}:R>)"
        )

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        action = "Modification" if self.existing else "Création"
        await interaction.response.edit_message(
            content=f"{action} du giveaway annulée.",
            view=None,
        )

    async def _on_date_select(self, interaction: discord.Interaction) -> None:
        self.selected_date = date.fromisoformat(interaction.data["values"][0])  # type: ignore[index]
        self._rebuild_components()
        await interaction.response.edit_message(content=self._summary_text(), view=self)

    async def _on_hour_select(self, interaction: discord.Interaction) -> None:
        self.selected_hour = int(interaction.data["values"][0])  # type: ignore[index]
        self._rebuild_components()
        await interaction.response.edit_message(content=self._summary_text(), view=self)

    async def _on_minute_select(self, interaction: discord.Interaction) -> None:
        self.selected_minute = int(interaction.data["values"][0])  # type: ignore[index]
        self._rebuild_components()
        await interaction.response.edit_message(content=self._summary_text(), view=self)

    async def _on_prev_week(self, interaction: discord.Interaction) -> None:
        self.day_offset = max(0, self.day_offset - 7)
        self._rebuild_components()
        await interaction.response.edit_message(content=self._summary_text(), view=self)

    async def _on_next_week(self, interaction: discord.Interaction) -> None:
        self.day_offset += 7
        self._rebuild_components()
        await interaction.response.edit_message(content=self._summary_text(), view=self)

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        dt_local = datetime.combine(
            self.selected_date,
            time(hour=self.selected_hour, minute=self.selected_minute),
            tzinfo=DEFAULT_TZ,
        )
        end_utc = dt_local.astimezone(timezone.utc)
        now_utc = datetime.now(timezone.utc)

        if end_utc <= now_utc:
            await interaction.response.send_message(
                "La date et l'heure choisies doivent être dans le futur.",
                ephemeral=True,
            )
            return

        if self.existing is not None:
            gid = self.existing["id"]
            updated = self.cog.giveaways_collection.find_one_and_update(
                {"id": gid, "status": "active"},
                {
                    "$set": {
                        "prize": self.prize,
                        "description": self.description,
                        "winner_count": self.winner_count,
                        "end_at": end_utc.isoformat(),
                    }
                },
                return_document=True,
            )
            if not updated:
                await interaction.response.edit_message(
                    content="Ce giveaway n'est plus actif.",
                    view=None,
                )
                return
            self.stop()
            await self.cog.refresh_giveaway_message(updated)
            await interaction.response.edit_message(
                content=f"Giveaway `{gid}` mis à jour.",
                view=None,
            )
            return

        giveaway_id = uuid.uuid4().hex[:8]
        data: dict[str, Any] = {
            "id": giveaway_id,
            "guild_id": self.guild.id,
            "channel_id": getattr(self.channel, "id", interaction.channel_id),
            "message_id": None,
            "host_id": self.host.id,
            "prize": self.prize,
            "description": self.description,
            "winner_count": self.winner_count,
            "end_at": end_utc.isoformat(),
            "participants": [],
            "winners": [],
            "status": "active",
            "created_at": now_utc.isoformat(),
        }

        embed = build_giveaway_embed(data)
        view = GiveawayView(self.cog, giveaway_id, disabled=False)

        msg = await self.channel.send(embed=embed, view=view)
        data["message_id"] = msg.id
        self.cog.giveaways_collection.insert_one(data)
        self.cog.bot.add_view(view, message_id=msg.id)
        self.stop()

        await interaction.response.edit_message(
            content=f"Giveaway créé (ID: `{giveaway_id}`).",
            view=None,
        )


class GiveawayModal(discord.ui.Modal):
    """Modale de saisie des infos du giveaway (puis ouverture du sélecteur date/heure)."""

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

        self.prize_input = discord.ui.TextInput(
            label="Prix",
            placeholder="Ex: Nitro, clé jeu, rôle VIP...",
            default=default_prize,
            max_length=120,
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

        if interaction.channel is None or interaction.guild is None:
            await interaction.response.send_message(
                "Commande utilisable uniquement dans un salon de serveur.",
                ephemeral=True,
            )
            return

        init_date: Optional[date] = None
        init_hour = 20
        init_minute = 0
        if self.existing is not None:
            end_local = datetime.fromisoformat(self.existing["end_at"]).astimezone(DEFAULT_TZ)
            init_date = end_local.date()
            init_hour = end_local.hour
            init_minute = (end_local.minute // 5) * 5

        picker = DateTimePickerView(
            self.cog,
            prize=prize,
            winner_count=winner_count,
            description=description,
            channel=interaction.channel,
            guild=interaction.guild,
            host=interaction.user,
            existing=self.existing,
            selected_date=init_date,
            selected_hour=init_hour,
            selected_minute=init_minute,
        )

        await interaction.response.send_message(
            content=picker._summary_text(),
            view=picker,
            ephemeral=True,
        )


class GiveawayCog(commands.Cog):
    """Gestion complète des giveaways avec MongoDB, modale, sélecteur date/heure et tirage auto."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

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
        active_giveaways = self.giveaways_collection.find({"status": "active"})
        for data in active_giveaways:
            message_id = data.get("message_id")
            if message_id:
                view = GiveawayView(self, data["id"], disabled=False)
                self.bot.add_view(view, message_id=int(message_id))

        if not self.check_giveaways.is_running():
            self.check_giveaways.start()

    def cog_unload(self) -> None:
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
                        f"🎉 Félicitations à {mentions} pour avoir remporté : **{finished['prize']}** !",
                        allowed_mentions=discord.AllowedMentions(users=True),
                    )
                else:
                    await msg.reply(
                        f"Le giveaway **{finished['prize']}** est terminé, mais il n'y avait aucun participant."
                    )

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

        lines = []
        for d in actives:
            end_utc = datetime.fromisoformat(d["end_at"])
            ts = int(end_utc.timestamp())
            lines.append(
                f"• **`{d['id']}`** — **{d['prize']}** (<#{d['channel_id']}>) — "
                f"{len(d.get('participants', []))} participant(s) — <t:{ts}:R>"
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