import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = Path(os.getenv("DATABASE_PATH", "pointeuse.sqlite3"))

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)


def connect():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    return db


def init_db():
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS settings (
            guild_id INTEGER PRIMARY KEY,
            channel_id INTEGER,
            reminder_minutes INTEGER NOT NULL DEFAULT 30
        );
        CREATE TABLE IF NOT EXISTS members (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('Reserviste', 'Militaire')),
            PRIMARY KEY (guild_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS shifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            last_reminder_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS confirmations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shift_id INTEGER NOT NULL,
            confirmer_id INTEGER NOT NULL,
            confirmed_at TEXT NOT NULL,
            checkpoint_at TEXT NOT NULL,
            UNIQUE(shift_id, confirmer_id, checkpoint_at)
        );
        """)


def now():
    return datetime.now(timezone.utc)


def parse_dt(value):
    return datetime.fromisoformat(value)


def fmt_duration(seconds):
    minutes = max(0, int(seconds // 60))
    return f"{minutes // 60} h {minutes % 60:02d} min"


def active_shift(db, guild_id, user_id):
    return db.execute("SELECT * FROM shifts WHERE guild_id=? AND user_id=? AND ended_at IS NULL", (guild_id, user_id)).fetchone()


def is_admin(interaction):
    return interaction.user.guild_permissions.manage_guild


@bot.event
async def on_ready():
    init_db()
    await bot.tree.sync()
    if not reminder_loop.is_running():
        reminder_loop.start()
    print(f"Connecté en tant que {bot.user}")


@bot.tree.command(name="configurer", description="Choisir le salon et la fréquence des rappels")
@app_commands.describe(salon="Salon dédié à la pointeuse", minutes="30 ou 60 minutes")
@app_commands.choices(minutes=[app_commands.Choice(name="30 minutes", value=30), app_commands.Choice(name="1 heure", value=60)])
async def configurer(interaction: discord.Interaction, salon: discord.TextChannel, minutes: app_commands.Choice[int]):
    if not is_admin(interaction):
        return await interaction.response.send_message("Il faut la permission Gérer le serveur pour configurer la pointeuse.", ephemeral=True)
    with connect() as db:
        db.execute("INSERT INTO settings(guild_id, channel_id, reminder_minutes) VALUES(?,?,?) ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id, reminder_minutes=excluded.reminder_minutes", (interaction.guild_id, salon.id, minutes.value))
    await interaction.response.send_message(f"Pointeuse configurée dans {salon.mention}, rappels toutes les {minutes.value} minutes.", ephemeral=True)


@bot.tree.command(name="statut", description="Définir ton statut : réserviste ou militaire")
@app_commands.choices(type_service=[app_commands.Choice(name="Réserviste (minimum 4 h)", value="Reserviste"), app_commands.Choice(name="Militaire (minimum 7 h)", value="Militaire")])
async def statut(interaction: discord.Interaction, type_service: app_commands.Choice[str]):
    with connect() as db:
        db.execute("INSERT INTO members(guild_id,user_id,status) VALUES(?,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET status=excluded.status", (interaction.guild_id, interaction.user.id, type_service.value))
    min_hours = 4 if type_service.value == "Reserviste" else 7
    await interaction.response.send_message(f"Ton statut est enregistré : **{type_service.name}**. Minimum à effectuer : **{min_hours} h**.", ephemeral=True)


@bot.tree.command(name="pointer", description="Commencer un service")
async def pointer(interaction: discord.Interaction):
    with connect() as db:
        member = db.execute("SELECT status FROM members WHERE guild_id=? AND user_id=?", (interaction.guild_id, interaction.user.id)).fetchone()
        if not member:
            return await interaction.response.send_message("Définis d’abord ton statut avec `/statut`.", ephemeral=True)
        if active_shift(db, interaction.guild_id, interaction.user.id):
            return await interaction.response.send_message("Tu as déjà un service en cours. Utilise `/fin` pour le terminer.", ephemeral=True)
        stamp = now().isoformat()
        db.execute("INSERT INTO shifts(guild_id,user_id,started_at,last_reminder_at) VALUES(?,?,?,?)", (interaction.guild_id, interaction.user.id, stamp, stamp))
        settings = db.execute("SELECT channel_id FROM settings WHERE guild_id=?", (interaction.guild_id,)).fetchone()
    await interaction.response.send_message("Service commencé, bon service !", ephemeral=True)
    if settings and settings["channel_id"]:
        channel = interaction.guild.get_channel(settings["channel_id"])
        if channel:
            await channel.send(f"🟢 {interaction.user.mention} commence son service.")


@bot.tree.command(name="fin", description="Terminer ton service")
async def fin(interaction: discord.Interaction):
    with connect() as db:
        shift = active_shift(db, interaction.guild_id, interaction.user.id)
        if not shift:
            return await interaction.response.send_message("Tu n’as pas de service en cours.", ephemeral=True)
        end = now()
        duration = (end - parse_dt(shift["started_at"])).total_seconds()
        db.execute("UPDATE shifts SET ended_at=? WHERE id=?", (end.isoformat(), shift["id"]))
        member = db.execute("SELECT status FROM members WHERE guild_id=? AND user_id=?", (interaction.guild_id, interaction.user.id)).fetchone()
    await interaction.response.send_message(f"Service terminé : **{fmt_duration(duration)}**.", ephemeral=True)
    with connect() as db:
        settings = db.execute("SELECT channel_id FROM settings WHERE guild_id=?", (interaction.guild_id,)).fetchone()
    if settings and settings["channel_id"]:
        channel = interaction.guild.get_channel(settings["channel_id"])
        if channel:
            await channel.send(f"⚪ {interaction.user.mention} termine son service : **{fmt_duration(duration)}**.")


@bot.tree.command(name="confirmer", description="Confirmer le service en cours d’un autre membre")
@app_commands.describe(personne="Membre dont tu confirmes le service")
async def confirmer(interaction: discord.Interaction, personne: discord.Member):
    if personne.id == interaction.user.id:
        return await interaction.response.send_message("Tu ne peux pas confirmer ton propre service.", ephemeral=True)
    with connect() as db:
        verifier = active_shift(db, interaction.guild_id, interaction.user.id)
        target = active_shift(db, interaction.guild_id, personne.id)
        if not verifier:
            return await interaction.response.send_message("Tu dois être pointé en service pour confirmer quelqu’un.", ephemeral=True)
        if not target:
            return await interaction.response.send_message("Cette personne n’a pas de service en cours.", ephemeral=True)
        checkpoint = target["last_reminder_at"]
        if checkpoint == target["started_at"]:
            return await interaction.response.send_message("Attends le premier rappel avant de confirmer ce service.", ephemeral=True)
        existing = db.execute("SELECT 1 FROM confirmations WHERE shift_id=? AND confirmer_id=? AND checkpoint_at=?", (target["id"], interaction.user.id, checkpoint)).fetchone()
        if existing:
            return await interaction.response.send_message("Tu as déjà confirmé cette personne pour ce rappel.", ephemeral=True)
        db.execute("INSERT INTO confirmations(shift_id,confirmer_id,confirmed_at,checkpoint_at) VALUES(?,?,?,?)", (target["id"], interaction.user.id, now().isoformat(), checkpoint))
        settings = db.execute("SELECT channel_id FROM settings WHERE guild_id=?", (interaction.guild_id,)).fetchone()
    await interaction.response.send_message(f"Tu confirmes que {personne.mention} était en service au moment du rappel.", ephemeral=True)
    if settings and settings["channel_id"]:
        channel = interaction.guild.get_channel(settings["channel_id"])
        if channel:
            await channel.send(f"✅ {interaction.user.mention} confirme que {personne.mention} était en service au dernier rappel.")


@bot.tree.command(name="sum", description="Afficher les heures de service du mois en cours")
async def sum_command(interaction: discord.Interaction, personne: discord.Member | None = None):
    guild_id = interaction.guild_id
    start_month = now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    with connect() as db:
        params = [guild_id, start_month.isoformat()]
        sql = "SELECT s.*, m.status FROM shifts s LEFT JOIN members m ON m.guild_id=s.guild_id AND m.user_id=s.user_id WHERE s.guild_id=? AND s.started_at>=?"
        if personne:
            sql += " AND s.user_id=?"
            params.append(personne.id)
        sql += " ORDER BY s.started_at"
        rows = db.execute(sql, params).fetchall()
    if not rows:
        return await interaction.response.send_message("Aucun service enregistré ce mois-ci.", ephemeral=True)
    totals = {}
    statuses = {}
    for row in rows:
        uid = row["user_id"]
        end = parse_dt(row["ended_at"]) if row["ended_at"] else now()
        totals[uid] = totals.get(uid, 0) + max(0, (end - parse_dt(row["started_at"])).total_seconds())
        statuses[uid] = row["status"] or "Non défini"
    lines = []
    for uid, seconds in sorted(totals.items(), key=lambda pair: pair[1], reverse=True):
        member = interaction.guild.get_member(uid)
        label = member.mention if member else f"<@{uid}>"
        hours = 4 if statuses[uid] == "Reserviste" else (7 if statuses[uid] == "Militaire" else None)
        min_text = f" · minimum {hours} h {'✅' if seconds >= hours * 3600 else '⏳'}" if hours else " · statut à définir"
        active = " · en service" if any(r["user_id"] == uid and not r["ended_at"] for r in rows) else ""
        lines.append(f"{label} — **{fmt_duration(seconds)}**{min_text}{active}")
    await interaction.response.send_message("**Heures du mois en cours**\n" + "\n".join(lines), ephemeral=True)


@tasks.loop(minutes=1)
async def reminder_loop():
    current = now()
    with connect() as db:
        settings = db.execute("SELECT * FROM settings WHERE channel_id IS NOT NULL").fetchall()
        for config in settings:
            guild = bot.get_guild(config["guild_id"])
            if not guild:
                continue
            channel = guild.get_channel(config["channel_id"])
            if not channel:
                continue
            active = db.execute("SELECT * FROM shifts WHERE guild_id=? AND ended_at IS NULL", (guild.id,)).fetchall()
            for shift in active:
                last = parse_dt(shift["last_reminder_at"])
                if current - last < timedelta(minutes=config["reminder_minutes"]):
                    continue
                cutoff = current.isoformat()
                await channel.send(f"⏱️ <@{shift['user_id']}> est-il/elle toujours en service ? Un autre membre actuellement pointé peut confirmer avec `/confirmer` en sélectionnant ce membre.")
                db.execute("UPDATE shifts SET last_reminder_at=? WHERE id=?", (cutoff, shift["id"]))


@reminder_loop.before_loop
async def before_reminders():
    await bot.wait_until_ready()


if not TOKEN:
    raise RuntimeError("Ajoute DISCORD_TOKEN dans le fichier .env")

init_db()
bot.run(TOKEN)

