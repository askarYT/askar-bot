import os
from dotenv import load_dotenv
import discord
from discord.ext import commands
from discord import app_commands
import logging
from logging.handlers import RotatingFileHandler

# --- Configuration avancée du logging ---
# 1. Créer le logger principal
logger = logging.getLogger()
logger.setLevel(logging.INFO) # Niveau de log minimal à traiter

# 2. Créer un formateur pour uniformiser le style des logs
log_format = logging.Formatter('%(asctime)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s', datefmt='%d-%m-%Y %H:%M:%S')

# 3. Créer un handler pour la console (ce que tu vois dans PuTTY)
console_handler = logging.StreamHandler()
console_handler.setFormatter(log_format)
logger.addHandler(console_handler)

# 4. Créer un handler pour les fichiers rotatifs (pour l'historique)
# Crée jusqu'à 5 fichiers de 5MB chacun.
file_handler = RotatingFileHandler('bot.log', maxBytes=5*1024*1024, backupCount=5, encoding='utf-8')
file_handler.setFormatter(log_format)
logger.addHandler(file_handler)

load_dotenv()
token = os.getenv('ASKAR_TOKEN')

# --- Gestionnaire d'erreurs pour les commandes d'application ---
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    """Gestionnaire d'erreurs global pour les commandes d'application."""
    # Si l'erreur est une CheckFailure (permission refusée), on l'ignore silencieusement.
    # Le message d'erreur est déjà envoyé à l'utilisateur par le décorateur.
    if isinstance(error, app_commands.CheckFailure):
        logging.warning(f"Permission refusée pour la commande '/{interaction.command.name}' par {interaction.user} (ID: {interaction.user.id}).")
        return
    # Pour toutes les autres erreurs, on affiche le traceback complet.
    logging.error(f"Une erreur non gérée est survenue pour la commande '/{interaction.command.name}':", exc_info=error)


class MyBot(commands.Bot):
    async def setup_hook(self):
        for extension in ['fun.random','fun.ping','fun.mimir','fun.poke','fun.sun','xp_system',
                          'notifications.youtube_notifier', 'notifications.twitch_notifier',
                          'twitch_follower', 'server.join_server', 'server.leave_server', 'moderation.kick',
                          'moderation.ban', 'moderation.softban', 'moderation.tempban', 'moderation.unban',
                          'moderation.warn', 'logs.log_core', 'logs.events_messages', 'logs.events_server',
                          'logs.events_members', 'logs.events_voice', 'logs.events_commands', 'misc.music','misc.invite',
                          'misc.giveaway']:
            await self.load_extension(f'cogs.{extension}')
            logging.info(f'Loaded: cogs.{extension}')

    async def on_ready(self):
        await bot.tree.sync()
        logging.info(f'STARTING BOT !')
        try:
            await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.playing, name =f"{bot.command_prefix}help"))
        except:
            logging.warning(f"Le status discord ne s'est pas initialisé correctement...")

        logging.info(f'Lancé en tant que {self.user} !')
        logging.info(f'Version de discord.py: {discord.__version__}')
        
    async def on_app_command_completion(self, interaction: discord.Interaction, command: app_commands.Command):
        """Log l'utilisation de chaque commande d'application (slash command)."""
        command_name = command.qualified_name
        user = interaction.user
        logging.info(f"Commande '/{command_name}' utilisée par {user} (ID: {user.id})")

    async def on_command_completion(self, ctx: commands.Context):
        """Log l'utilisation de chaque commande à préfixe."""
        command_name = ctx.command.qualified_name
        user = ctx.author
        logging.info(f"Commande '{ctx.prefix}{command_name}' utilisée par {user} (ID: {user.id})")

intents = discord.Intents.all()
bot = MyBot(command_prefix='.', intents=intents)

# On attache le gestionnaire d'erreurs directement à l'arbre des commandes.
bot.tree.on_error = on_app_command_error

bot.run(token, log_handler=None) # On désactive le handler par défaut de discord.py car on a le nôtre