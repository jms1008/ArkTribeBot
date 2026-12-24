import asyncio
import datetime
import logging
import os

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from cogs.server_status import get_guild_servers
from utils import bus
from utils.i18n import resolve_lang, t

logger = logging.getLogger("ArkTribeBot")


PAGE_SIZE = 10  # Entradas por página en el dashboard de Blacklist


def build_blacklist_embed(rows: list, page: int = 0, lang: str = "es") -> discord.Embed:
    """Construye el embed de la Blacklist en formato compacto paginado."""
    total = len(rows)
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * PAGE_SIZE
    chunk = rows[start : start + PAGE_SIZE]

    # Contar enemigos y neutrales para la cabecera
    n_enemies = sum(1 for r in rows if (r["is_enemy"] if "is_enemy" in r.keys() else 1) == 1)
    n_neutrals = total - n_enemies

    embed = discord.Embed(
        title=t("blacklist.title", lang),
        color=discord.Color.from_rgb(40, 40, 40),
    )

    if not rows:
        embed.description = t("blacklist.empty", lang)
    else:
        lines = []
        current_section = None

        # Cabecera con estadísticas
        lines.append(t("blacklist.badges", lang, enemies=n_enemies, neutrals=n_neutrals, total=total))
        lines.append("")

        for row in chunk:
            is_enemy = row["is_enemy"] if "is_enemy" in row.keys() else 1

            # Separadores de sección
            if is_enemy == 1 and current_section != "Enemigos":
                lines.append(t("blacklist.section.enemies", lang))
                current_section = "Enemigos"
            elif is_enemy == 0 and current_section != "Neutrales":
                lines.append("")
                lines.append(t("blacklist.section.neutrals", lang))
                current_section = "Neutrales"

            # Ocultar notas genéricas de K4Ultra que son repetitivas
            raw_note = row["notes"] or ""
            is_k4_default = raw_note.lower().startswith("auto-detectado") or raw_note.lower().startswith(
                "pasaporte registrado"
            )

            nota_corta = ""
            if raw_note and not is_k4_default:
                nota_corta = (raw_note[:35] + "...") if len(raw_note) > 35 else raw_note

            tribe_txt = row["tribe"] or "???"
            map_txt = row["map"] or "???"

            try:
                num = row["entry_number"] or row["id"]
            except (KeyError, IndexError):
                num = row["id"]

            if is_enemy == 1:
                lines.append(f"> `#{str(num).zfill(3)}` 🔴 **{row['player']}** · {tribe_txt} · {map_txt}")
                if nota_corta:
                    lines.append(f">  ╰ 📝 *{nota_corta}*")
            else:
                lines.append(f"> `#{str(num).zfill(3)}` ⚪ **{row['player']}** · {tribe_txt} · {map_txt}")
                if nota_corta:
                    lines.append(f">  ╰ 📝 *{nota_corta}*")

        embed.description = "\n".join(lines).strip()
        embed.set_footer(text=t("blacklist.footer", lang, page=page + 1, pages=total_pages, total=total))
    return embed, page, total_pages


async def update_blacklist_dashboards(bot, guild_id: int, page: int = 0):
    """Actualiza todos los mensajes de lista negra (dashboards)."""

    db = bot.db
    cursor = await db.execute("SELECT * FROM blacklist_messages WHERE guild_id = ?", (guild_id,))
    dashboards = await cursor.fetchall()

    if not dashboards:
        return

    # Recuperación de registros de la Blacklist
    db = bot.db
    cursor = await db.execute(
        "SELECT * FROM blacklist WHERE guild_id = ? ORDER BY is_enemy DESC, id DESC",
        (guild_id,),
    )
    rows = await cursor.fetchall()

    lang = await resolve_lang(bot, guild_id, "periodic")
    embed, current_page, total_pages = build_blacklist_embed(rows, page, lang=lang)
    view = BlacklistView(bot, rows, current_page, lang=lang)
    messages_to_remove = []

    for dash in dashboards:
        try:
            channel = bot.get_channel(dash["channel_id"]) or await bot.fetch_channel(dash["channel_id"])
            if channel:
                message = await channel.fetch_message(dash["message_id"])
                await message.edit(embed=embed, view=view)
            else:
                messages_to_remove.append(dash["id"])
        except (discord.NotFound, discord.Forbidden):
            messages_to_remove.append(dash["id"])
        except Exception as e:
            logger.error(f"Error actualizando blacklist dash {dash['id']}: {e}")

    # Purgado de dashboards inactivos o inaccesibles
    if messages_to_remove:
        db = bot.db
        for mid in messages_to_remove:
            await db.execute("DELETE FROM blacklist_messages WHERE id = ?", (mid,))
        await db.commit()


async def update_kda_dashboards(bot, guild_id: int):
    """Actualiza todos los mensajes persistentes del Rancómetro (Cazador de Mancos)."""
    db = bot.db
    cursor = await db.execute("SELECT * FROM kda_messages WHERE guild_id = ?", (guild_id,))
    dashboards = await cursor.fetchall()

    if not dashboards:
        return

    lang = await resolve_lang(bot, guild_id, "periodic")

    # Generación del Leaderboard de Mortalidad
    db = bot.db
    cursor = await db.execute(
        """
        SELECT player_name, deaths
        FROM tribe_kda
        WHERE guild_id = ?
        ORDER BY deaths DESC
    """,
        (guild_id,),
    )
    rows = await cursor.fetchall()

    # Calcular total de muertes de la tribu para las barras
    total_tribe_deaths = sum(row["deaths"] for row in rows) if rows else 0

    # Obtener pico de muertes/hora por jugador (máximo de muertes en cualquier ventana de 1h)
    peak_dph_map = {}
    try:
        c_peak = await db.execute(
            """
            SELECT player_name, strftime('%Y-%m-%d %H', died_at) as hora, COUNT(*) as cnt
            FROM tribe_death_log
            WHERE guild_id = ?
            GROUP BY player_name, hora
            """,
            (guild_id,),
        )
        for peak_row in await c_peak.fetchall():
            pname = peak_row["player_name"]
            cnt = peak_row["cnt"]
            if pname not in peak_dph_map or cnt > peak_dph_map[pname]:
                peak_dph_map[pname] = cnt
    except aiosqlite.OperationalError as e:
        logger.debug(f"[Warfare] Tabla peak_dph no disponible aún: {e}")

    # Obtener aliases de K4Ultra para nombres legibles
    alias_map = {}
    try:
        c_alias = await db.execute(
            "SELECT player_name, alias FROM k4ultra_aliases WHERE guild_id = ?",
            (guild_id,),
        )
        for a_row in await c_alias.fetchall():
            alias_map[a_row["player_name"]] = a_row["alias"]
    except aiosqlite.OperationalError as e:
        logger.debug(f"[Warfare] Tabla k4ultra_aliases no disponible: {e}")

    def resolve_display_name(player_name):
        """Usa el alias de K4Ultra si existe, si no devuelve el nombre tal cual."""
        alias = alias_map.get(player_name)
        if alias:
            return alias
        return player_name

    if not rows:
        embed = discord.Embed(
            title=t("kda.empty_title", lang),
            description=t("kda.empty_desc", lang),
            color=discord.Color.from_rgb(43, 45, 49),
        )
        embed.set_footer(text=t("kda.empty_footer", lang))
    else:
        import random as _rng

        def get_mortality_rank(d):
            if d <= 5:
                return (t("kda.rank.1", lang), "🐣")
            if d <= 15:
                return (t("kda.rank.2", lang), "🥚")
            if d <= 40:
                return (t("kda.rank.3", lang), "🦖")
            if d <= 80:
                return (t("kda.rank.4", lang), "🛌")
            if d <= 150:
                return (t("kda.rank.5", lang), "⚰️")
            return (t("kda.rank.6", lang), "👑")

        def get_bar(d, total, length=10):
            if total == 0:
                return "░" * length
            filled = round((d / total) * length)
            filled = max(0, min(filled, length))
            return "▓" * filled + "░" * (length - filled)

        # Cabecera del Top 1 especial
        top1 = rows[0]
        top1_name = resolve_display_name(top1["player_name"])
        top1_rank, top1_emoji = get_mortality_rank(top1["deaths"])
        top1_pct = (top1["deaths"] / total_tribe_deaths * 100) if total_tribe_deaths > 0 else 0
        top1_peak = peak_dph_map.get(top1["player_name"])

        lines = []
        lines.append(t("kda.king", lang, name=top1_name))
        lines.append(t("kda.king_desc", lang, deaths=top1["deaths"]))
        peak_txt = t("kda.king_peak", lang, peak=top1_peak) if top1_peak else ""
        lines.append(
            t(
                "kda.king_line",
                lang,
                emoji=top1_emoji,
                rank=top1_rank,
                bar=get_bar(top1["deaths"], total_tribe_deaths),
                pct=f"{top1_pct:.0f}",
                peak=peak_txt,
            )
        )
        lines.append("")
        lines.append(t("kda.total_deaths", lang, total=total_tribe_deaths))
        lines.append("─────────────────────────────")

        # Resto de jugadores en texto compacto
        for idx, row in enumerate(rows[1:15], start=2):
            deaths = row["deaths"]
            player = resolve_display_name(row["player_name"])
            rank_title, rank_emoji = get_mortality_rank(deaths)
            bar = get_bar(deaths, total_tribe_deaths)
            pct = (deaths / total_tribe_deaths * 100) if total_tribe_deaths > 0 else 0
            peak = peak_dph_map.get(row["player_name"])

            medalla = "🥈" if idx == 2 else "🥉" if idx == 3 else "☠️"
            peak_str = t("kda.entry_peak", lang, peak=peak) if peak else ""

            lines.append(t("kda.entry_name", lang, medal=medalla, idx=idx, player=player))
            lines.append(
                t(
                    "kda.entry_line",
                    lang,
                    emoji=rank_emoji,
                    rank=rank_title,
                    bar=bar,
                    deaths=deaths,
                    pct=f"{pct:.0f}",
                    peak=peak_str,
                )
            )
            lines.append("")

        embed = discord.Embed(
            title=t("kda.title", lang),
            description="\n".join(lines),
            color=discord.Color.from_rgb(139, 0, 0),
        )

        footer_frases = t("kda.footer_phrases", lang).split("\n")
        embed.set_footer(text=t("kda.footer", lang, phrase=_rng.choice(footer_frases)))

    messages_to_remove = []

    for dash in dashboards:
        try:
            channel = bot.get_channel(dash["channel_id"]) or await bot.fetch_channel(dash["channel_id"])
            if channel:
                message = await channel.fetch_message(dash["message_id"])
                await message.edit(embed=embed)
            else:
                messages_to_remove.append(dash["id"])
        except (discord.NotFound, discord.Forbidden):
            messages_to_remove.append(dash["id"])
        except Exception as e:
            logger.error(f"Error actualizando KDA dash {dash['id']}: {e}")

    # Purgado de dashboards inactivos
    if messages_to_remove:
        db = bot.db
        for mid in messages_to_remove:
            await db.execute("DELETE FROM kda_messages WHERE id = ?", (mid,))
        await db.commit()


class AddBlacklistModal(discord.ui.Modal, title="Añadir a Blacklist"):
    player = discord.ui.TextInput(label="Nombre del Jugador", placeholder="Ej: xXDarkHunterXx")
    tribe = discord.ui.TextInput(label="Tribu", placeholder="Ej: Los Malos", required=False)
    map_name = discord.ui.TextInput(label="Mapa", placeholder="Ej: Fjordur", required=False)
    notes = discord.ui.TextInput(
        label="Notas",
        placeholder="Razón del ban o información relevante",
        style=discord.TextStyle.paragraph,
        required=False,
    )

    def __init__(self, bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        db = self.bot.db
        # K4Ultra ya registra como neutral a todo el que ve: si el jugador existe se
        # marca como enemigo en vez de duplicarlo.
        existing = await db.fetchone(
            "SELECT id FROM blacklist WHERE player = ? AND guild_id = ? ORDER BY is_enemy DESC, id LIMIT 1",
            (self.player.value, interaction.guild_id),
        )
        if existing:
            await db.execute(
                "UPDATE blacklist SET is_enemy = 1, tribe = COALESCE(NULLIF(?, ''), tribe), "
                "map = COALESCE(NULLIF(?, ''), map), notes = COALESCE(NULLIF(?, ''), notes) WHERE id = ?",
                (self.tribe.value, self.map_name.value, self.notes.value, existing["id"]),
            )
            await db.commit()
            await interaction.response.send_message(
                f"✅ **{self.player.value}** ya estaba registrado: ahora figura como enemigo.", ephemeral=True
            )
            await update_blacklist_dashboards(self.bot, interaction.guild_id)
            return

        cursor = await db.execute(
            "SELECT COALESCE(MAX(entry_number), 0) AS max_num FROM blacklist WHERE guild_id = ?",
            (interaction.guild_id,),
        )
        row = await cursor.fetchone()
        next_num = (row["max_num"] if row else 0) + 1
        await db.execute(
            "INSERT INTO blacklist (guild_id, player, tribe, map, notes, is_enemy, entry_number) VALUES (?, ?, ?, ?, ?, 1, ?)",
            (
                interaction.guild_id,
                self.player.value,
                self.tribe.value or "Desconocido",
                self.map_name.value or "Desconocido",
                self.notes.value or "",
                next_num,
            ),
        )
        await db.commit()
        await interaction.response.send_message(
            f"✅ **{self.player.value}** añadido a la Blacklist.", ephemeral=True
        )
        await update_blacklist_dashboards(self.bot, interaction.guild_id)


class ModifyBlacklistModal(discord.ui.Modal, title="Modificar entrada de Blacklist"):
    entry_id = discord.ui.TextInput(label="ID de la entrada", placeholder="Número ID")
    campo = discord.ui.TextInput(
        label="Campo a modificar",
        placeholder="player | tribe | map | notes | is_enemy",
    )
    nuevo_valor = discord.ui.TextInput(
        label="Nuevo valor",
        style=discord.TextStyle.paragraph,
    )

    def __init__(self, bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        from utils.parsing import ALLOWED_BLACKLIST_FIELDS

        # Restringimos el modal a un subconjunto editable por el usuario final
        # (last_seen/total_hours se mantienen sólo a través de procesos internos).
        valid_fields = ALLOWED_BLACKLIST_FIELDS - {"last_seen", "total_hours"}
        campo = self.campo.value.strip().lower()
        if campo not in valid_fields:
            await interaction.response.send_message(
                f"❌ Campo inválido. Usa: {', '.join(sorted(valid_fields))}", ephemeral=True
            )
            return
        try:
            bid = int(self.entry_id.value)
        except ValueError:
            await interaction.response.send_message("❌ El ID debe ser un número.", ephemeral=True)
            return

        valor = self.nuevo_valor.value
        if campo == "is_enemy":
            if valor not in ("0", "1"):
                await interaction.response.send_message(
                    "❌ Para is_enemy, el valor debe ser 0 (Neutral) o 1 (Enemigo).",
                    ephemeral=True,
                )
                return
            valor = int(valor)

        db = self.bot.db
        cursor = await db.execute(
            "SELECT id FROM blacklist WHERE entry_number = ? AND guild_id = ?",
            (
                bid,
                interaction.guild_id,
            ),
        )
        if not await cursor.fetchone():
            await interaction.response.send_message(
                f"❌ No existe la entrada ID {bid} o no te pertenece.",
                ephemeral=True,
            )
            return
        await db.execute(
            f"UPDATE blacklist SET {campo} = ? WHERE entry_number = ? AND guild_id = ?",
            (valor, bid, interaction.guild_id),
        )
        await db.commit()

        await interaction.response.send_message(
            f"✅ ID {bid} actualizado: **{campo}** → {valor}",
            ephemeral=True,
        )
        await update_blacklist_dashboards(self.bot, interaction.guild_id)


class DeleteBlacklistModal(discord.ui.Modal, title="Eliminar de Blacklist"):
    entry_id = discord.ui.TextInput(label="ID de la Entrada", placeholder="Número ID", min_length=1)

    def __init__(self, bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        try:
            bid = int(self.entry_id.value)
        except ValueError:
            await interaction.response.send_message("❌ El ID debe ser un número.", ephemeral=True)
            return

        db = self.bot.db
        await db.execute(
            "DELETE FROM blacklist WHERE entry_number = ? AND guild_id = ?",
            (
                bid,
                interaction.guild_id,
            ),
        )
        await db.commit()

        await interaction.response.send_message(f"🗑️ Entrada ID {bid} eliminada.", ephemeral=True)
        await update_blacklist_dashboards(self.bot, interaction.guild_id)


async def build_player_detail_embed(bot, player_name: str, guild_id: int) -> discord.Embed:
    """Construye un embed detallado para un jugador, cruzando datos de Blacklist, K4Ultra y KDA."""
    lang = await resolve_lang(bot, guild_id, "periodic")
    embed = discord.Embed(title=t("pd.title", lang, name=player_name), color=discord.Color.dark_orange())

    db = bot.db

    # --- Check si es Miembro de la Tribu Propia ---
    c_own = await db.execute(
        "SELECT members_json FROM k4ultra_fixed_tribes WHERE guild_id = ? AND is_own = 1", (guild_id,)
    )
    own_row = await c_own.fetchone()
    is_tribe_member = False
    if own_row:
        import json

        try:
            own_members = {m.lower() for m in json.loads(own_row["members_json"])}
            if player_name.lower() in own_members:
                is_tribe_member = True
        except (json.JSONDecodeError, TypeError) as e:
            logger.warning(f"[Warfare] members_json inválido en tribu propia: {e}")

    # --- 0. Alias y Identidad ---
    cursor = await db.execute(
        "SELECT alias FROM k4ultra_aliases WHERE player_name = ? AND guild_id = ?",
        (player_name, guild_id),
    )
    alias_row = await cursor.fetchone()
    if alias_row:
        embed.title = t("pd.title_alias", lang, name=player_name, alias=alias_row["alias"])

    desc = []
    c_ids = await db.execute(
        "SELECT secondary_name FROM player_identities_link WHERE primary_name = ? AND guild_id = ?",
        (player_name, guild_id),
    )
    old_ids = await c_ids.fetchall()
    if old_ids:
        old_lst = ", ".join([r["secondary_name"] for r in old_ids])
        desc.append(t("pd.old_names", lang, names=old_lst))
    embed.description = "\n\n".join(desc) if desc else ""

    # --- 1. Datos de Blacklist ---
    cursor = await db.execute(
        "SELECT tribe, map, notes, created_at, last_seen, total_hours, is_enemy FROM blacklist WHERE player = ? AND guild_id = ? LIMIT 1",
        (
            player_name,
            guild_id,
        ),
    )
    bl_row = await cursor.fetchone()

    status_msg = t("pd.status.passive", lang)
    if is_tribe_member:
        status_msg = t("pd.status.member", lang)
        embed.color = discord.Color.green()
    elif bl_row:
        # Comprobar si es enemigo o neutral
        is_enemy_val = bl_row["is_enemy"] if "is_enemy" in bl_row.keys() else 1
        if is_enemy_val == 1:
            status_msg = t("pd.status.enemy", lang)
            embed.color = discord.Color.red()
        else:
            status_msg = t("pd.status.neutral", lang)
            embed.color = discord.Color.light_grey()

        notes_str = bl_row["notes"] if bl_row["notes"] else t("pd.notes_none", lang)
        if "Pasaporte registrado (K4Ultra)" in notes_str and len(notes_str) > 35:
            # Limpiar texto autogenerado si hay notas escritas manualmente por el jugador
            notes_str = notes_str.replace("Pasaporte registrado (K4Ultra) | ", "")
            notes_str = notes_str.replace("Pasaporte registrado (K4Ultra)", "").strip()
            if notes_str.startswith("|"):
                notes_str = notes_str[1:].strip()
            if notes_str.startswith("["):
                # El delimitador manual de notas a veces es | [De Alias]:
                pass
        embed.add_field(
            name=t("pd.field.tribe", lang), value=bl_row["tribe"] or t("pd.tribe_unknown", lang), inline=True
        )
        embed.add_field(
            name=t("pd.field.origin_map", lang), value=bl_row["map"] or t("pd.map_unknown", lang), inline=True
        )
        embed.add_field(name=t("pd.field.notes", lang), value=notes_str, inline=False)
    else:
        not_in = t("pd.not_in_blacklist", lang)
        if embed.description is None or embed.description == "":
            embed.description = not_in
        else:
            embed.description += f"\n\n{not_in}"

    # --- 2. Estadísticas de Juego (K4Ultra) ---
    cursor = await db.execute(
        "SELECT SUM(total_minutes) as t_mins FROM k4ultra_playtime WHERE player_name = ? AND guild_id = ?",
        (
            player_name,
            guild_id,
        ),
    )
    playtime_row = await cursor.fetchone()
    total_hours = (playtime_row["t_mins"] / 60) if playtime_row and playtime_row["t_mins"] else 0.0

    # --- 3. Estado Online y Map Orbit ---
    cursor = await db.execute(
        "SELECT map_name, start_time FROM k4ultra_sessions WHERE player_name = ? AND is_active = 1 AND guild_id = ? LIMIT 1",
        (
            player_name,
            guild_id,
        ),
    )
    active_session = await cursor.fetchone()

    if active_session:
        since = active_session["start_time"][11:16] if active_session["start_time"] else "?"
        online_str = t("pd.online", lang, map=active_session["map_name"], since=since)
    else:
        # Buscar el último mapa en el que estuvo conectado
        cursor = await db.execute(
            "SELECT map_name FROM k4ultra_sessions WHERE player_name = ? AND is_active = 0 AND guild_id = ? ORDER BY end_time DESC LIMIT 1",
            (
                player_name,
                guild_id,
            ),
        )
        offline_session = await cursor.fetchone()
        if offline_session:
            online_str = t("pd.offline_seen", lang, map=offline_session["map_name"])
        else:
            online_str = t("pd.offline", lang)

    embed.add_field(name=t("pd.field.status", lang), value=online_str, inline=True)
    embed.add_field(
        name=t("pd.field.total_time", lang), value=t("pd.hours", lang, h=f"{total_hours:.1f}"), inline=True
    )

    # Historial de Desplazamiento (Últimos 3 mapas visitados cronológicamente)
    cursor = await db.execute(
        "SELECT map_name FROM k4ultra_sessions WHERE player_name = ? AND guild_id = ? ORDER BY start_time DESC LIMIT 20",
        (
            player_name,
            guild_id,
        ),
    )
    recent_sessions = await cursor.fetchall()

    orbit_list = []
    for r in recent_sessions:
        m_name = r["map_name"]
        # Filtrar si el mapa actual es igual al anterior registrado (evitar duplicados consecutivos)
        if not orbit_list or orbit_list[-1] != m_name:
            orbit_list.append(m_name)
        if len(orbit_list) >= 3:
            break

    if orbit_list:
        # Invertimos el orden para mostrar la ruta cronológicamente (Pasado -> Reciente)
        orbit_list.reverse()
        orbit_str = " -> ".join(orbit_list)
        embed.add_field(name=t("pd.field.orbit", lang), value=f"`{orbit_str}`", inline=False)

    # --- 4. Análisis Horario y Predicción ---
    from datetime import datetime

    now = datetime.now()
    current_hour = now.hour

    cursor = await db.execute(
        "SELECT strftime('%H', start_time) as h, COUNT(*) as c FROM k4ultra_sessions WHERE player_name = ? AND guild_id = ? GROUP BY h",
        (
            player_name,
            guild_id,
        ),
    )
    hour_data = await cursor.fetchall()

    total_sessions = sum(h["c"] for h in hour_data)
    prob = 0
    vulnerability_window = t("pd.vuln.undetermined", lang)

    if total_sessions > 0:
        # Predicción para la próxima hora
        next_hour = (current_hour + 1) % 24
        next_hour_str = f"{next_hour:02d}"

        matches = [h["c"] for h in hour_data if h["h"] == next_hour_str]
        if matches:
            prob = int((matches[0] / total_sessions) * 100)

        # Ventana de Vulnerabilidad (Bloque de 4 horas con menos actividad)
        # Simplificado: buscar la hora con 0 sesiones
        inactive_hours = []
        recorded_hours = {int(h["h"]) for h in hour_data}
        for i in range(24):
            if i not in recorded_hours:
                inactive_hours.append(i)

        if inactive_hours:
            # Buscar el bloque más largo de horas inactivas
            vulnerability_window = t("pd.vuln.dawn", lang)
            if len(inactive_hours) >= 4:
                # Ejemplo: 03:00 - 07:00
                vulnerability_window = t(
                    "pd.vuln.between", lang, a=f"{min(inactive_hours):02d}", b=f"{max(inactive_hours):02d}"
                )

    embed.add_field(name=t("pd.field.vuln", lang), value=vulnerability_window, inline=True)
    embed.add_field(name=t("pd.field.prob", lang), value=f"{prob}%", inline=True)

    # --- 5. PVP y Alts ---
    cursor = await db.execute(
        "SELECT deaths FROM tribe_kda WHERE player_name = ? AND guild_id = ?",
        (player_name, guild_id),
    )
    death_row = await cursor.fetchone()
    deaths = death_row["deaths"] if death_row else 0

    cursor = await db.execute(
        "SELECT character_name FROM tribe_characters WHERE player_name = ? AND guild_id = ?",
        (player_name, guild_id),
    )
    chars = await cursor.fetchall()
    chars_str = ", ".join([f"`{c['character_name']}`" for c in chars]) if chars else t("pd.chars_none", lang)

    embed.add_field(
        name=t("pd.field.deaths", lang),
        value=t("pd.deaths_value", lang, deaths=deaths),
        inline=False,
    )
    embed.add_field(name=t("pd.field.alts", lang), value=chars_str, inline=False)

    # --- 6. Grado de Peligro (1-5 💀) ---
    threat = 1
    if total_hours > 50:
        threat += 1
    if bl_row:
        threat += 1
    if deaths > 50:
        threat += 1

    threat_str = "💀" * threat + "▫️" * (5 - threat)
    embed.add_field(name=t("pd.field.threat", lang), value=f"`{threat_str}`", inline=True)
    embed.add_field(name=t("pd.field.record_type", lang), value=status_msg, inline=True)

    # --- 7. Aliados ---
    cursor = await db.execute(
        """
        SELECT player2 as ally, probability_score FROM k4ultra_relationships WHERE player1 = ? AND guild_id = ?
        UNION
        SELECT player1 as ally, probability_score FROM k4ultra_relationships WHERE player2 = ? AND guild_id = ?
        ORDER BY probability_score DESC LIMIT 3
        """,
        (
            player_name,
            guild_id,
            player_name,
            guild_id,
        ),
    )
    allies = await cursor.fetchall()
    ally_text = (
        "\n".join([f"• **{a['ally']}** ({a['probability_score']}%)" for a in allies])
        if allies
        else t("pd.allies_none", lang)
    )
    embed.add_field(name=t("pd.field.allies", lang), value=ally_text, inline=False)
    return embed


class PlayerDetailSelect(discord.ui.Select):
    def __init__(self, bot, rows):
        self.bot = bot
        options = []
        if not rows:
            # Opcion dummy necesaria para poder registrar la vista persistente al inicio
            options.append(discord.SelectOption(label="Cargando...", value="none_dummy_value"))
        else:
            seen: set[str] = set()
            for row in rows:
                name = row["player"]
                # Discord rechaza el panel entero si dos opciones comparten valor.
                if name in seen:
                    continue
                seen.add(name)
                if len(name) > 100:
                    name = name[:97] + "..."
                tribe_desc = row["tribe"]
                if len(tribe_desc) > 100:
                    tribe_desc = tribe_desc[:97] + "..."
                options.append(
                    discord.SelectOption(
                        label=name,
                        description=f"Tribu: {tribe_desc}",
                        value=row["player"],
                    )
                )

        super().__init__(
            placeholder="Ver detalles de un jugador (K4Ultra)...",
            min_values=1,
            max_values=1,
            options=options,
            row=1,
            custom_id="warfare_player_detail_select",
        )

    async def callback(self, interaction: discord.Interaction):
        player_name = self.values[0]
        if player_name == "none_dummy_value":
            await interaction.response.send_message(
                "El menú se está actualizando, cierra este mensaje y reintenta en el dashboard nuevo.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        guild_id = interaction.guild_id or 0
        embed = await build_player_detail_embed(self.bot, player_name, guild_id)
        await interaction.followup.send(embed=embed, ephemeral=True)


class BlacklistView(discord.ui.View):
    def __init__(self, bot, rows=None, page: int = 0, lang: str = "es"):
        super().__init__(timeout=None)
        self.bot = bot
        self.rows = rows or []
        self.page = page
        self.lang = lang
        total_pages = max(1, (len(self.rows) + PAGE_SIZE - 1) // PAGE_SIZE)

        # Etiquetas traducibles de los botones de acción.
        self.add_btn.label = t("blacklist.btn.add", lang)
        self.modify_btn.label = t("blacklist.btn.modify", lang)
        self.delete_btn.label = t("blacklist.btn.delete", lang)

        # Select de Jugadores para esta página
        start = page * PAGE_SIZE
        chunk = self.rows[start : start + PAGE_SIZE]
        self.add_item(PlayerDetailSelect(bot, chunk))

        # Deshabilitar flechas si no hay páginas
        self.prev_btn.disabled = page == 0
        self.next_btn.disabled = page >= total_pages - 1

    @discord.ui.button(
        label="Añadir",
        style=discord.ButtonStyle.success,
        custom_id="blacklist_add_btn",
        emoji="➕",
        row=0,
    )
    async def add_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddBlacklistModal(self.bot))

    @discord.ui.button(
        label="Modificar",
        style=discord.ButtonStyle.secondary,
        custom_id="blacklist_modify_btn",
        emoji="📝",
        row=0,
    )
    async def modify_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Modal real de edición rápida (ID + campo + valor). Para ediciones con
        # varios campos a la vez sigue existiendo /blacklist editar.
        await interaction.response.send_modal(ModifyBlacklistModal(self.bot))

    @discord.ui.button(
        label="Eliminar",
        style=discord.ButtonStyle.danger,
        custom_id="blacklist_delete_btn",
        emoji="🗑️",
        row=0,
    )
    async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(DeleteBlacklistModal(self.bot))

    @discord.ui.button(
        label="◀️",
        style=discord.ButtonStyle.blurple,
        custom_id="blacklist_prev_btn",
        row=2,
    )
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Página anterior de la Blacklist."""
        new_page = max(0, self.page - 1)
        await self._update_page(interaction, new_page)

    @discord.ui.button(
        label="▶️",
        style=discord.ButtonStyle.blurple,
        custom_id="blacklist_next_btn",
        row=2,
    )
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Página siguiente de la Blacklist."""
        total_pages = max(1, (len(self.rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        new_page = min(total_pages - 1, self.page + 1)
        await self._update_page(interaction, new_page)

    async def _update_page(self, interaction: discord.Interaction, new_page: int):
        """Carga los datos frescos, construye el embed de la página pedida y edita el mensaje."""
        db = self.bot.db
        cursor = await db.execute(
            "SELECT * FROM blacklist WHERE guild_id = ? ORDER BY is_enemy DESC, id DESC",
            (interaction.guild_id,),
        )
        rows = await cursor.fetchall()

        lang = await resolve_lang(self.bot, interaction.guild_id, "periodic")
        embed, current_page, _ = build_blacklist_embed(rows, new_page, lang=lang)
        new_view = BlacklistView(self.bot, rows, current_page, lang=lang)
        await interaction.response.edit_message(embed=embed, view=new_view)


class Warfare(commands.Cog):
    # Grupo unificado de blacklist (antes /blacklist, /bl_editar).
    blacklist_grp = app_commands.Group(name="blacklist", description="Lista negra de enemigos (KOS).")

    def __init__(self, bot):
        self.bot = bot

    # --- Bus de eventos: Warfare es dueño de los dashboards Blacklist y KDA. ---

    @commands.Cog.listener()
    async def on_blacklist_updated(self, guild_id: int):
        """Refresca el dashboard de blacklist cuando algún cog la modifica."""
        try:
            await update_blacklist_dashboards(self.bot, guild_id)
        except Exception as e:
            logger.error(f"[Warfare] Refresh blacklist falló (guild {guild_id}): {e}")

    @commands.Cog.listener()
    async def on_kda_updated(self, guild_id: int):
        """Refresca el dashboard de KDA cuando algún cog modifica deaths/kills."""
        try:
            await update_kda_dashboards(self.bot, guild_id)
        except Exception as e:
            logger.error(f"[Warfare] Refresh KDA falló (guild {guild_id}): {e}")

    async def setup_dashboard(self, guild_id: int, channel: discord.TextChannel):
        """Inicializa el dashboard interactivo de Blacklist."""
        from cogs.management import get_info_texts

        info_lang = await resolve_lang(self.bot, guild_id, "periodic")
        info_embed = discord.Embed(
            description=get_info_texts(info_lang)["blacklist"],
            color=discord.Color.from_rgb(43, 45, 49),
        )
        await channel.send(embed=info_embed)

        db = self.bot.db
        cursor = await db.execute(
            "SELECT * FROM blacklist WHERE guild_id = ? ORDER BY is_enemy DESC, id DESC",
            (guild_id,),
        )
        rows = await cursor.fetchall()

        lang = await resolve_lang(self.bot, guild_id, "periodic")
        embed, _, _ = build_blacklist_embed(rows, 0, lang=lang)
        view = BlacklistView(self.bot, rows, lang=lang)
        msg = await channel.send(embed=embed, view=view)
        await asyncio.sleep(0.5)

        db = self.bot.db
        await db.execute(
            "INSERT INTO blacklist_messages (guild_id, channel_id, message_id) VALUES (?, ?, ?)",
            (guild_id, channel.id, msg.id),
        )
        await db.commit()
        # Rutina de seguridad para asegurar el esquema correcto (Migración legacy)
        asyncio.create_task(self.check_schema())

    async def check_schema(self):
        db = self.bot.db
        # Comprobación de existencia del esquema antiguo (steam_id vs id)
        try:
            # Intento de lectura de la columna ID (Nuevo estándar)
            await db.execute("SELECT id FROM blacklist LIMIT 1")
        except aiosqlite.OperationalError:
            # Falla de lectura: Detectado esquema antiguo
            logger.warning("⚠️ Detectada versión antigua de Blacklist. Migrando tabla...")
            try:
                backup_name = f"blacklist_backup_{int(datetime.datetime.now().timestamp())}"
                await db.execute(f"ALTER TABLE blacklist RENAME TO {backup_name}")
                logger.info(f"✅ Tabla antigua renombrada a {backup_name}")

                await db.execute("""
                    CREATE TABLE blacklist (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        player TEXT,
                        tribe TEXT,
                        map TEXT,
                        notes TEXT,
                        created_at TEXT
                    )
                """)
                logger.info("✅ Nueva tabla blacklist creada con schema correcto.")
                await db.commit()
            except Exception as e:
                logger.error(f"❌ Error durante la migración de Blacklist: {e}")

    # --- Funciones de Autocompletado ---
    async def tribe_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        db = self.bot.db
        cursor = await db.execute(
            "SELECT DISTINCT tribe FROM blacklist WHERE tribe LIKE ? AND guild_id = ? ORDER BY tribe ASC LIMIT 25",
            (
                f"%{current}%",
                interaction.guild_id,
            ),
        )
        rows = await cursor.fetchall()

        choices = [app_commands.Choice(name=row[0], value=row[0]) for row in rows if row[0]]
        # Retorno de coincidencias o permite texto libre por defecto (Discord behavior)
        return choices

    async def warfare_map_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Autocomplete dinámico de mapas basado en los servidores del Guild."""
        servers = await get_guild_servers(self.bot, interaction.guild_id)
        choices = [name for name in servers.keys() if current.lower() in name.lower()]
        return [app_commands.Choice(name=m, value=m) for m in choices[:25]]

    # --- Definición de Comandos ---

    @blacklist_grp.command(
        name="panel",
        description="Muestra el dashboard de la Blacklist (Auto-actualizable).",
    )
    async def blacklist(self, interaction: discord.Interaction):
        await interaction.response.defer(
            thinking=True
        )  # Aplazamiento de respuesta para prevenir Timeout de la interacción

        # Generación del placeholder inicial (Actualización sincrónica inminente)
        lang = await resolve_lang(self.bot, interaction.guild_id, "command", interaction.user.id)
        embed = discord.Embed(title=t("common.loading", lang), color=discord.Color.dark_grey())
        await interaction.followup.send(embed=embed)
        message = await interaction.original_response()

        db = self.bot.db
        await db.execute(
            "INSERT INTO blacklist_messages (guild_id, channel_id, message_id) VALUES (?, ?, ?)",
            (interaction.guild_id, interaction.channel_id, message.id),
        )
        await db.commit()

        await update_blacklist_dashboards(self.bot, interaction.guild_id)

    @blacklist_grp.command(
        name="editar",
        description="Edita los campos de un jugador en la Blacklist (tribu, mapa, notas, etc.).",
    )
    @app_commands.describe(
        jugador="Nombre del jugador (nombre de Steam)",
        tribu="Nombre de la tribu",
        mapa="Mapa principal del jugador",
        personaje="Nombre del personaje en el juego (se puede usar varias veces para añadir alts)",
        notas="Notas o información relevante",
        enemigo="¿Es enemigo?",
    )
    @app_commands.choices(
        enemigo=[
            app_commands.Choice(name="Sí (Enemigo)", value="1"),
            app_commands.Choice(name="No (Neutral)", value="0"),
        ]
    )
    async def bl_editar(
        self,
        interaction: discord.Interaction,
        jugador: str,
        tribu: str = None,
        mapa: str = None,
        personaje: str = None,
        notas: str = None,
        enemigo: app_commands.Choice[str] = None,
    ):
        lang = await resolve_lang(self.bot, interaction.guild_id, "command", interaction.user.id)
        if not await interaction.client.is_authorized_admin(interaction):
            await interaction.response.send_message(t("common.denied", lang), ephemeral=True)
            return

        db = self.bot.db

        # Verificar si el jugador existe en la blacklist
        cursor = await db.execute(
            "SELECT entry_number FROM blacklist WHERE player = ? AND guild_id = ?",
            (jugador, interaction.guild_id),
        )
        bl_row = await cursor.fetchone()

        # Si no está en la blacklist, lo añadimos automáticamente
        if not bl_row:
            cursor2 = await db.execute(
                "SELECT COALESCE(MAX(entry_number), 0) AS max_num FROM blacklist WHERE guild_id = ?",
                (interaction.guild_id,),
            )
            max_row = await cursor2.fetchone()
            next_num = (max_row["max_num"] if max_row else 0) + 1
            await db.execute(
                "INSERT INTO blacklist (guild_id, player, tribe, map, notes, is_enemy, created_at, entry_number) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    interaction.guild_id,
                    jugador,
                    tribu or "Desconocido",
                    mapa or "Desconocido",
                    notas or "",
                    int(enemigo.value) if enemigo else 1,
                    datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    next_num,
                ),
            )
            await db.commit()
            was_new = True
        else:
            was_new = False
            updates = {}
            if tribu is not None:
                updates["tribe"] = tribu
            if mapa is not None:
                updates["map"] = mapa
            if notas is not None:
                updates["notes"] = notas
            if enemigo is not None:
                updates["is_enemy"] = int(enemigo.value)

            if updates:
                # Defensa en profundidad: verificar columnas contra whitelist antes de interpolar.
                from utils.parsing import ALLOWED_BLACKLIST_FIELDS

                safe_keys = [k for k in updates if k in ALLOWED_BLACKLIST_FIELDS]
                if safe_keys:
                    set_clause = ", ".join(f"{k} = ?" for k in safe_keys)
                    values = [updates[k] for k in safe_keys] + [bl_row["entry_number"], interaction.guild_id]
                    await db.execute(
                        f"UPDATE blacklist SET {set_clause} WHERE entry_number = ? AND guild_id = ?",
                        values,
                    )
                    await db.commit()

        # Gestión del personaje (nombre in-game) en tribe_characters
        if personaje is not None:
            try:
                cursor = await db.execute(
                    "SELECT character_name FROM tribe_characters WHERE player_name = ? AND character_name = ? AND guild_id = ?",
                    (jugador, personaje, interaction.guild_id),
                )
                if not await cursor.fetchone():
                    await db.execute(
                        "INSERT INTO tribe_characters (guild_id, player_name, character_name) VALUES (?, ?, ?)",
                        (interaction.guild_id, jugador, personaje),
                    )
                    await db.commit()
            except Exception as e:
                logger.error(f"[bl_editar] Error al guardar personaje: {e}")

        # Resumen de cambios
        changes = []
        if was_new:
            changes.append(t("bl.editar.added", lang))
        if tribu is not None:
            changes.append(t("bl.editar.field.tribe", lang, v=tribu))
        if mapa is not None:
            changes.append(t("bl.editar.field.map", lang, v=mapa))
        if personaje is not None:
            changes.append(t("bl.editar.field.char", lang, v=personaje))
        if notas is not None:
            changes.append(t("bl.editar.field.notes", lang, v=notas))
        if enemigo is not None:
            yn = t("bl.editar.yes" if enemigo.value == "1" else "bl.editar.no", lang)
            changes.append(t("bl.editar.field.enemy", lang, v=yn))

        if not changes:
            await interaction.response.send_message(t("bl.editar.no_changes", lang), ephemeral=True)
            return

        await interaction.response.send_message(
            t("bl.editar.updated", lang, jugador=jugador, changes="\n".join(changes)),
            ephemeral=True,
        )
        self.bot.dispatch(bus.BLACKLIST_UPDATED, interaction.guild_id)

    @app_commands.command(name="sos", description="¡ALERTA DE RAID! Envía una señal de ayuda.")
    @app_commands.describe(
        tipo="Tipo de amenaza (Opcional)",
        mapa="Mapa del ataque (Opcional)",
        atacantes="Número aprox. de enemigos",
        defensores="Número de aliados presentes",
        notas="Información extra",
    )
    @app_commands.choices(
        tipo=[
            app_commands.Choice(name="🔴 RAIDEO (Base Principal)", value="Raideo"),
            app_commands.Choice(name="🟠 FOB Enemiga", value="FOB"),
            app_commands.Choice(name="🟡 Soaking (Tanqueo)", value="Soaking"),
            app_commands.Choice(name="⚔️ PvP Masivo", value="PvP"),
            app_commands.Choice(name="👀 Scouting Hostil", value="Scouting"),
        ]
    )
    @app_commands.autocomplete(mapa=warfare_map_autocomplete)
    async def sos(
        self,
        interaction: discord.Interaction,
        tipo: app_commands.Choice[str] = None,
        mapa: str = None,
        atacantes: int = None,
        defensores: int = None,
        notas: str = None,
    ):
        # Recuperación del Rol SOS desde variables de entorno
        role_id = os.getenv("SOS_ROLE_ID")
        role_mention = f"<@&{role_id}>" if role_id else "@everyone"

        # Idioma del servidor (el embed es público para toda la tribu).
        lang = await resolve_lang(self.bot, interaction.guild_id, "command")

        # Cabecera unificada: emoji + tipo (o genérico). Mismo color en ambos
        # casos para que el cliente de Discord no agrupe distinto.
        tipo_label = tipo.value.upper() if tipo else t("sos.generic_label", lang)
        embed = discord.Embed(
            title=t("sos.title", lang, tipo=tipo_label),
            color=discord.Color.brand_red(),
        )

        # Badges en la primera línea: mapa, fuerzas, hora. La hora se emite como
        # timestamp de Discord para que cada miembro la vea en SU zona horaria.
        import time as _time

        epoch = int(_time.time())
        badges = []
        if mapa:
            badges.append(f"🗺️ `{mapa}`")
        if atacantes is not None:
            badges.append(f"⚔️ `{atacantes}` {t('sos.enemies', lang)}")
        if defensores is not None:
            badges.append(f"🛡️ `{defensores}` {t('sos.allies', lang)}")
        badges.append(f"🕒 <t:{epoch}:t>")

        desc_lines = [
            "  ·  ".join(badges),
            "",
            t("sos.requester", lang, user=interaction.user.mention),
        ]

        if not tipo and not mapa and atacantes is None and defensores is None and not notas:
            # Sin parámetros: alerta genérica.
            desc_lines.append("")
            desc_lines.append(t("sos.general_call", lang))
        elif notas:
            desc_lines.append("")
            desc_lines.append(t("sos.notes_header", lang))
            desc_lines.append(f"> {notas}")

        embed.description = "\n".join(desc_lines)
        embed.set_footer(text=t("sos.footer", lang))

        # Broadcast de la alerta al canal de registro
        # Con el botón "Solucionado", como ya decía la guía y hacen los avisos automáticos.
        from main import PoliciaSosView

        await interaction.channel.send(content=role_mention, embed=embed, view=PoliciaSosView())
        # Confirmación efímera en el idioma del solicitante.
        ack_lang = await resolve_lang(self.bot, interaction.guild_id, "command", interaction.user.id)
        await interaction.response.send_message(t("sos.sent", ack_lang), ephemeral=True)

    # --- K/D/A Tracker (Ranking Manco) ---

    @app_commands.command(
        name="ranking",
        description="Muestra el panel en vivo del Rancómetro (Contador de Muertes).",
    )
    async def ranking(self, interaction: discord.Interaction):
        await interaction.response.defer()

        lang = await resolve_lang(self.bot, interaction.guild_id, "command", interaction.user.id)
        embed = discord.Embed(title=t("common.loading", lang), color=discord.Color.dark_red())
        await interaction.followup.send(embed=embed)
        message = await interaction.original_response()

        db = self.bot.db
        await db.execute(
            "INSERT INTO kda_messages (guild_id, channel_id, message_id) VALUES (?, ?, ?)",
            (interaction.guild_id, interaction.channel_id, message.id),
        )
        await db.commit()

        await update_kda_dashboards(self.bot, interaction.guild_id)


async def setup(bot):
    await bot.add_cog(Warfare(bot))
