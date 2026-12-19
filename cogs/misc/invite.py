from __future__ import annotations

import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

logger = logging.getLogger(__name__)

# Durées alignées sur l'interface Discord (en secondes)
EXPIRATION_CHOICES: list[app_commands.Choice[int]] = [
    app_commands.Choice(name="30 minutes", value=1800),
    app_commands.Choice(name="1 heure", value=3600),
    app_commands.Choice(name="6 heures", value=21600),
    app_commands.Choice(name="12 heures", value=43200),
    app_commands.Choice(name="1 jour", value=86400),
    app_commands.Choice(name="7 jours", value=604800),
    app_commands.Choice(name="30 jours", value=2592000),
    app_commands.Choice(name="Jamais", value=0),
]

MAX_USES_CHOICES: list[app_commands.Choice[int]] = [
    app_commands.Choice(name="Illimité", value=0),
    app_commands.Choice(name="1 utilisation", value=1),
    app_commands.Choice(name="5 utilisations", value=5),
    app_commands.Choice(name="10 utilisations", value=10),
    app_commands.Choice(name="25 utilisations", value=25),
    app_commands.Choice(name="50 utilisations", value=50),
    app_commands.Choice(name="100 utilisations", value=100),
]


def _format_duration(seconds: int) -> str:
    """Formate une durée en secondes de façon lisible en français."""
    if seconds <= 0:
        return "Jamais"
    mapping = {
        1800: "30 minutes",
        3600: "1 heure",
        21600: "6 heures",
        43200: "12 heures",
        86400: "1 jour",
        604800: "7 jours",
        2592000: "30 jours",
    }
    if seconds in mapping:
        return mapping[seconds]
    days, rem = divmod(seconds, 86400)
    hours, _ = divmod(rem, 3600)
    parts = []
    if days:
        parts.append(f"{days}j")
    if hours:
        parts.append(f"{hours}h")
    return " ".join(parts) if parts else f"{seconds}s"


class InviteCog(commands.Cog):
    """Commandes utilitaires liées à la création d'invitations."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name="invite",
        description="Crée un nouveau lien d'invitation unique pour un salon.",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        salon="Salon cible (par défaut : le salon actuel)",
        expire_apres="Durée avant expiration (par défaut : 30 jours)",
        max_utilisations="Nombre maximum d'utilisations (par défaut : illimité)",
        role="Rôle facultatif (affiché à titre indicatif, non assigné auto par l'API standard)",
    )
    @app_commands.choices(
        expire_apres=EXPIRATION_CHOICES,
        max_utilisations=MAX_USES_CHOICES,
    )
    async def create_invite(
        self,
        interaction: discord.Interaction,
        salon: Optional[discord.abc.GuildChannel] = None,
        expire_apres: int = 2592000,
        max_utilisations: int = 0,
        role: Optional[discord.Role] = None,
    ) -> None:
        """Génère une invitation Discord unique dans le salon demandé."""
        if interaction.guild is None:
            await interaction.response.send_message(
                "Cette commande doit être utilisée sur un serveur.",
                ephemeral=True,
            )
            return

        target_channel = salon or interaction.channel
        if not isinstance(
            target_channel,
            (discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.ForumChannel),
        ):
            await interaction.response.send_message(
                "Le salon sélectionné ne permet pas de créer une invitation.",
                ephemeral=True,
            )
            return

        # Vérification des permissions du bot sur le salon cible
        bot_member = interaction.guild.me
        if bot_member is None:
            await interaction.response.send_message(
                "Impossible de vérifier les permissions du bot.",
                ephemeral=True,
            )
            return

        perms = target_channel.permissions_for(bot_member)
        if not (perms.create_instant_invite or perms.manage_guild):
            await interaction.response.send_message(
                f"Je n'ai pas la permission de créer une invitation dans {target_channel.mention}.",
                ephemeral=True,
            )
            return

        try:
            # unique=True garantit la création d'un nouveau lien distinct même avec des paramètres identiques
            invite = await target_channel.create_invite(
                max_age=expire_apres,
                max_uses=max_utilisations,
                temporary=False,
                unique=True,
                reason=f"Invitation créée via /invite par {interaction.user} ({interaction.user.id})",
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                f"Permissions insuffisantes pour créer une invitation dans {target_channel.mention}.",
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            logger.exception("Échec de création d'invitation dans %s", target_channel.id)
            await interaction.response.send_message(
                f"Erreur Discord lors de la création de l'invitation : `{exc}`",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title="Nouvelle invitation créée",
            description=invite.url,
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Salon", value=target_channel.mention, inline=True)
        embed.add_field(name="Expire après", value=_format_duration(expire_apres), inline=True)
        embed.add_field(
            name="Utilisations max",
            value="Illimité" if max_utilisations == 0 else str(max_utilisations),
            inline=True,
        )

        if role is not None:
            embed.add_field(
                name="Rôle (facultatif)",
                value=f"{role.mention}\n-# Non appliqué automatiquement par l'API bot standard",
                inline=False,
            )

        embed.set_footer(text=f"Demandé par {interaction.user}")

        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    """Point d'entrée d'extension pour discord.py."""
    await bot.add_cog(InviteCog(bot))