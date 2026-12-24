import json
import logging
import time
from collections import Counter
from datetime import datetime, timezone

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs import server_status
from cogs.server_status import get_guild_servers
from utils.guilds import bot_left_guild
from utils.i18n import GAME_ASA, get_game_mode, resolve_lang, t

logger = logging.getLogger("ArkTribeBot")

# Ventana (minutos) durante la que una nueva detección se AÑADE al mensaje de
# alerta existente en vez de crear uno nuevo. Pasada la ventana, el mensaje
# viejo se borra y se envía uno fresco (para que el usuario reciba notificación,
# ya que las ediciones de Discord no notifican).
ALERT_REUSE_WINDOW_MIN = 60


class AlarmDismissView(discord.ui.View):
    """Vista con botón para eliminar el mensaje de alerta."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Silenciar",
        style=discord.ButtonStyle.success,
        emoji="✅",
        custom_id="dismiss_alarm_btn",
    )
    async def dismiss_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            await interaction.message.delete()
            if not interaction.response.is_done():
                await interaction.response.send_message("Alarma silenciada.", ephemeral=True)
        except Exception as e:
            logger.debug(f"[Alarma] Dismiss falló (mensaje ya eliminado o sin permisos): {e}")


async def _get_trusted_members(bot, guild_id: int) -> set[str]:
    """Devuelve el set de jugadores (en lowercase) que NO deben disparar alarma:
    miembros de la tribu propia + miembros de tribus marcadas como aliadas.

    Se lee de `k4ultra_fixed_tribes` filtrando por `is_own = 1 OR is_ally = 1`.
    """
    trusted: set[str] = set()
    rows = await bot.db.fetchall(
        "SELECT members_json FROM k4ultra_fixed_tribes WHERE guild_id = ? AND (is_own = 1 OR is_ally = 1)",
        (guild_id,),
    )
    for row in rows:
        try:
            members = json.loads(row["members_json"])
            for m in members:
                trusted.add(m.lower())
        except (json.JSONDecodeError, TypeError) as e:
            logger.warning(f"[Alarma] members_json inválido en tribu fijada: {e}")
    return trusted


def _format_alert_content(map_name: str, entries: list[dict], lang: str) -> str:
    """Renderiza el contenido del DM de alerta: cabecera + lista de intrusos con hora.

    La hora se emite como timestamp de Discord (``<t:epoch:t>``) para que cada
    usuario la vea en SU zona horaria local (el reloj del servidor no es el del
    jugador). Entradas antiguas pueden traer "time" (HH:MM literal) en vez de
    "ts" — se renderizan tal cual como fallback.
    """
    lines = [t("alarm.dm.header", lang, map=map_name), ""]
    for e in entries:
        lines.append(t("alarm.dm.entry", lang, player=e["name"], mapa=map_name))
    lines.append("")
    lines.append(t("alarm.dm.footer", lang))
    return "\n".join(lines)


async def _deliver_intruder_alert(bot, guild_id: int, user_id: int, map_name: str, intruders: list[str]):
    """Entrega la alerta de intrusos por DM agrupando en un mensaje-resumen.

    Comportamiento:
    - Si existe un mensaje de alerta reciente (< ALERT_REUSE_WINDOW_MIN) para este
      usuario+mapa, se EDITA añadiendo los nuevos intrusos a la lista (sin generar
      un mensaje nuevo → menos ruido en la conversación).
    - Si no existe o ya es viejo, se borra el anterior (si sigue vivo) y se envía
      un mensaje nuevo con lista fresca (las ediciones no notifican; un mensaje
      nuevo sí).
    - Si el usuario tiene los DMs cerrados, se registra en el log y se desiste.
    """
    db = bot.db
    lang = await resolve_lang(bot, guild_id, "command", user_id)
    now = datetime.now(timezone.utc)
    now_iso = now.strftime("%Y-%m-%d %H:%M:%S")
    # Epoch para timestamps de Discord (<t:..:t>): cada cliente lo muestra en
    # su hora local, independientemente de la zona horaria del servidor.
    epoch = int(time.time())

    new_entries = [{"name": n, "ts": epoch} for n in intruders]

    try:
        user = bot.get_user(user_id) or await bot.fetch_user(user_id)
    except discord.NotFound:
        logger.warning(f"[Alarma] Usuario {user_id} no existe, no se envía DM.")
        return
    if user is None:
        return

    row = await db.fetchone(
        "SELECT message_id, intruders_json, updated_at FROM alarm_alert_messages "
        "WHERE guild_id = ? AND user_id = ? AND map_name = ?",
        (guild_id, user_id, map_name),
    )

    # ¿Hay un mensaje reciente que podamos reutilizar?
    reuse = False
    if row and row["message_id"] and row["updated_at"]:
        try:
            stored = datetime.fromisoformat(row["updated_at"]).replace(tzinfo=timezone.utc)
            age_min = (now - stored).total_seconds() / 60
            reuse = age_min < ALERT_REUSE_WINDOW_MIN
        except ValueError:
            reuse = False

    try:
        dm = user.dm_channel or await user.create_dm()

        if reuse:
            try:
                msg = await dm.fetch_message(row["message_id"])
                try:
                    entries = json.loads(row["intruders_json"]) or []
                except (json.JSONDecodeError, TypeError):
                    entries = []
                entries.extend(new_entries)
                await msg.edit(content=_format_alert_content(map_name, entries, lang))
                await db.execute(
                    "UPDATE alarm_alert_messages SET intruders_json = ?, updated_at = ? "
                    "WHERE guild_id = ? AND user_id = ? AND map_name = ?",
                    (json.dumps(entries), now_iso, guild_id, user_id, map_name),
                )
                await db.commit()
                return
            except (discord.NotFound, discord.Forbidden):
                # El usuario lo silenció/borró → continuamos con mensaje nuevo.
                pass

        # Mensaje nuevo: borrar el viejo si sigue vivo (mantiene 1 alerta por mapa).
        if row and row["message_id"]:
            try:
                old = await dm.fetch_message(row["message_id"])
                await old.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        msg = await dm.send(
            content=_format_alert_content(map_name, new_entries, lang),
            view=AlarmDismissView(),
        )
        await db.execute(
            "INSERT OR REPLACE INTO alarm_alert_messages "
            "(guild_id, user_id, map_name, message_id, intruders_json, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (guild_id, user_id, map_name, msg.id, json.dumps(new_entries), now_iso),
        )
        await db.commit()

    except discord.Forbidden:
        logger.warning(f"[Alarma] No se puede enviar DM a {user_id} (DMs cerrados). Mapa={map_name}.")
    except Exception as e:
        logger.error(f"[Alarma] Error entregando alerta DM a {user_id}: {e}")


async def _deliver_population_alert(
    bot, guild_id: int, user_id: int, map_name: str, delta: int, current_count: int
):
    lang = await resolve_lang(bot, guild_id, "command", user_id)
    lines = [
        t("alarm.dm.header_asa", lang, map=map_name),
        "",
        t("alarm.dm.entry_asa", lang, delta=delta, mapa=map_name, total=current_count),
        "",
        t("alarm.dm.footer", lang),
    ]
    content = "\n".join(lines)

    try:
        user = bot.get_user(user_id) or await bot.fetch_user(user_id)
        if user:
            await user.send(content)
    except discord.Forbidden:
        logger.warning(f"[Alarma] No se puede enviar DM a {user_id} (DMs cerrados). Mapa={map_name}.")
    except Exception as e:
        logger.error(f"[Alarma] Error enviando alerta ASA a {user_id}: {e}")


async def _fetch_user_alarms(bot, guild_id: int, user_id: int) -> list[dict]:
    """Alarmas de un usuario concreto en un guild. Usado por el Select para
    saber qué mapas ya tiene activos el usuario que interactúa."""
    if getattr(bot, "db", None) is not None:
        rows = await bot.db.fetchall(
            "SELECT map_name, channel_id FROM map_alarms WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
    else:
        async with aiosqlite.connect(bot.db_name) as db:
            db.row_factory = aiosqlite.Row
            c = await db.execute(
                "SELECT map_name, channel_id FROM map_alarms WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
            rows = await c.fetchall()
    return [{"map_name": r["map_name"], "channel_id": r["channel_id"]} for r in rows]


async def _fetch_guild_alarms(bot, guild_id: int) -> list[dict]:
    """Todas las alarmas del guild (de todos los usuarios). Usado por el embed
    del panel compartido."""
    if getattr(bot, "db", None) is not None:
        rows = await bot.db.fetchall(
            "SELECT user_id, map_name, channel_id FROM map_alarms WHERE guild_id = ? ORDER BY map_name, user_id",
            (guild_id,),
        )
    else:
        async with aiosqlite.connect(bot.db_name) as db:
            db.row_factory = aiosqlite.Row
            c = await db.execute(
                "SELECT user_id, map_name, channel_id FROM map_alarms WHERE guild_id = ? ORDER BY map_name, user_id",
                (guild_id,),
            )
            rows = await c.fetchall()
    return [{"user_id": r["user_id"], "map_name": r["map_name"], "channel_id": r["channel_id"]} for r in rows]


async def build_alarmas_embed(bot, guild_id: int) -> discord.Embed:
    """Construye el embed compartido del panel de alarmas del servidor.

    Patrón visual unificado (Blacklist/Scouting/Ranking):
    - Header en mayúscula
    - Badges de contador (🗺️ N · 👥 M)
    - Sección con items en formato ``#NN 🟢 **mapa** + watchers``
    - Footer con hint del comando
    """
    lang = await resolve_lang(bot, guild_id, "periodic")
    embed = discord.Embed(
        title=t("alarm.title", lang),
        color=discord.Color.from_rgb(255, 100, 0),
    )

    alarms = await _fetch_guild_alarms(bot, guild_id)
    logger.info(f"[Alarma] build_alarmas_embed guild={guild_id} → {len(alarms)} alarmas activas")

    if not alarms:
        embed.description = t("alarm.empty", lang)
        embed.set_footer(text=t("alarm.empty_footer", lang))
        return embed

    # Agrupar por mapa.
    by_map: dict[str, list[int]] = {}
    for a in alarms:
        by_map.setdefault(a["map_name"], []).append(a["user_id"])

    total_watchers = sum(len(v) for v in by_map.values())
    unique_watchers = len({uid for uids in by_map.values() for uid in uids})

    lines: list[str] = [
        t("alarm.badges", lang, maps=len(by_map), unique=unique_watchers, subs=total_watchers),
        "",
        t("alarm.section", lang),
    ]

    for idx, map_name in enumerate(sorted(by_map.keys()), start=1):
        watchers = by_map[map_name]
        mentions = " · ".join(f"<@{uid}>" for uid in watchers)
        count = len(watchers)
        word = t("alarm.watcher_one", lang) if count == 1 else t("alarm.watcher_many", lang)
        lines.append(t("alarm.map_line", lang, idx=idx, map=map_name, count=count, word=word))
        lines.append(f"  └ {mentions}")

    embed.description = "\n".join(lines).strip()
    embed.set_footer(text=t("alarm.footer", lang))
    return embed


class AlarmasPanelView(discord.ui.View):
    """Vista del panel COMPARTIDO de alarmas de la tribu.

    El panel es público (visible para todos los miembros) y refleja el estado
    global. Cuando un miembro pulsa el Select, se le abre una vista efímera
    con el estado de SUS alarmas para ese mapa concreto.

    El Select NO marca mapas como activos porque el panel lo ve gente con
    configuraciones distintas — el estado individual aparece al pulsar.
    """

    def __init__(self, bot, servers: list = None, lang: str = "es"):
        super().__init__(timeout=None)
        self.bot = bot
        self.lang = lang

        # Etiquetas traducibles de la vista.
        self.select_mapa.placeholder = t("alarm.select_placeholder", lang)
        self.refresh_btn.label = t("alarm.btn.refresh", lang)

        options = []
        if servers:
            for s in servers[:25]:
                options.append(discord.SelectOption(label=s, value=s))

        if not options:
            options.append(discord.SelectOption(label="Sin servidores", value="none"))

        self.select_mapa.options = options

    @discord.ui.select(placeholder="Selecciona un mapa del clúster...", custom_id="alarm_panel_select_map")
    async def select_mapa(self, interaction: discord.Interaction, select: discord.ui.Select):
        if select.values[0] == "none":
            await interaction.response.send_message("No hay servidores configurados.", ephemeral=True)
            return

        selected = select.values[0]
        guild_id = interaction.guild_id
        user_id = interaction.user.id

        # Comprobar si ya está activada para ofrecer la acción correcta
        already_active = (
            await self.bot.db.fetchone(
                "SELECT 1 FROM map_alarms WHERE guild_id = ? AND user_id = ? AND map_name = ?",
                (guild_id, user_id, selected),
            )
            is not None
        )

        # Vista efímera con acciones directas para ese mapa concreto
        action_view = AlarmActionView(self.bot, selected, already_active, interaction.message)
        status = "🟢 **Activa**" if already_active else "🔴 **Inactiva**"
        await interaction.response.send_message(
            f"📍 Mapa: **{selected}** — Estado: {status}\n"
            f"👉 *Usa los botones para cambiar el estado de la alarma.*",
            view=action_view,
            ephemeral=True,
        )

    @discord.ui.button(
        label="Refrescar",
        style=discord.ButtonStyle.secondary,
        emoji="🔄",
        custom_id="alarm_panel_refresh",
    )
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Vuelve a leer la DB y reconstruye el embed compartido + el Select."""
        guild_id = interaction.guild_id

        servers = await get_guild_servers(self.bot, guild_id)
        server_names = list(servers.keys()) if servers else []

        # El panel es compartido: el embed muestra estado global, el Select
        # queda neutro (sin marca de "activa" porque el panel lo ven varios
        # usuarios con configs distintas). Cada usuario verá su estado
        # personal en el ephemeral que aparece al pulsar.
        lang = await resolve_lang(self.bot, guild_id, "periodic")
        new_view = AlarmasPanelView(self.bot, server_names, lang=lang)
        new_embed = await build_alarmas_embed(self.bot, guild_id)
        await interaction.response.edit_message(embed=new_embed, view=new_view)


class AlarmActionView(discord.ui.View):
    """Vista efímera que aparece tras seleccionar un mapa.
    Contiene el mapa seleccionado directamente en la instancia,
    eliminando el bug de estado perdido."""

    def __init__(self, bot, map_name: str, is_active: bool, parent_message: discord.Message = None):
        super().__init__(timeout=60)
        self.bot = bot
        self.map_name = map_name
        self.parent_message = parent_message
        # Desactivar el botón que no aplica
        if is_active:
            self.btn_on.disabled = True
        else:
            self.btn_off.disabled = True

    async def _refresh_parent(self, interaction: discord.Interaction):
        """Actualiza el embed del panel compartido para reflejar el cambio global."""
        if not self.parent_message:
            return
        try:
            embed = await build_alarmas_embed(self.bot, interaction.guild_id)
            await self.parent_message.edit(embed=embed)
        except Exception as e:
            logger.error(f"[Alarma] Error actualizando panel principal: {e}")

    @discord.ui.button(label="Encender 🔔", style=discord.ButtonStyle.success)
    async def btn_on(self, interaction: discord.Interaction, button: discord.ui.Button):
        user_id = interaction.user.id
        guild_id = interaction.guild_id
        channel_id = interaction.channel_id

        await self.bot.db.execute(
            "INSERT OR REPLACE INTO map_alarms (guild_id, user_id, map_name, channel_id) VALUES (?, ?, ?, ?)",
            (guild_id, user_id, self.map_name, channel_id),
        )
        await self.bot.db.commit()

        self.btn_on.disabled = True
        self.btn_off.disabled = False
        on_lang = await resolve_lang(self.bot, guild_id, "command", user_id)
        await interaction.response.edit_message(
            content=t("alarm.cmd.on", on_lang, map=self.map_name),
            view=self,
        )
        await self._refresh_parent(interaction)

    @discord.ui.button(label="Apagar 🔕", style=discord.ButtonStyle.danger)
    async def btn_off(self, interaction: discord.Interaction, button: discord.ui.Button):
        user_id = interaction.user.id
        guild_id = interaction.guild_id

        await self.bot.db.execute(
            "DELETE FROM map_alarms WHERE guild_id = ? AND user_id = ? AND map_name = ?",
            (guild_id, user_id, self.map_name),
        )
        await self.bot.db.commit()

        self.btn_off.disabled = True
        self.btn_on.disabled = False
        off_lang = await resolve_lang(self.bot, guild_id, "command", user_id)
        await interaction.response.edit_message(
            content=t("alarm.cmd.off", off_lang, map=self.map_name),
            view=self,
        )
        await self._refresh_parent(interaction)


class Alarma(commands.Cog):
    # Grupo unificado de alarmas de intrusos (antes /alarma, /alarmas).
    alarma_grp = app_commands.Group(name="alarma", description="Alarmas de intrusos por mapa.")

    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_view(AlarmasPanelView(self.bot))
        self.check_alarms_loop.start()

    def cog_unload(self):
        self.check_alarms_loop.cancel()

    @commands.Cog.listener()
    async def on_trusted_members_changed(self, guild_id: int):
        """Limpia el snapshot de jugadores conocidos del guild al cambiar la
        lista de tribu propia o tribus aliadas. Así el siguiente tick re-evalúa
        a todos los jugadores online — útil cuando alguien deja de ser confiable
        pero sigue conectado (su nombre estaría cacheado y no dispararía alarma).
        """
        try:
            cursor = await self.bot.db.execute("DELETE FROM map_last_players WHERE guild_id = ?", (guild_id,))
            await self.bot.db.commit()
            logger.info(
                f"[Alarma] Snapshot de map_last_players limpiado para guild={guild_id} "
                f"({cursor.rowcount} mapas reseteados) tras cambio de miembros confiables."
            )
        except Exception as e:
            logger.error(f"[Alarma] Error limpiando snapshot tras TRUSTED_MEMBERS_CHANGED: {e}")

    async def mapa_autocomplete(self, interaction: discord.Interaction, current: str):
        servers = await get_guild_servers(self.bot, interaction.guild_id)
        return [
            app_commands.Choice(name=name, value=name)
            for name in servers.keys()
            if current.lower() in name.lower()
        ][:25]

    @alarma_grp.command(
        name="activar",
        description="Activa o desactiva tu alarma de intrusos para un mapa.",
    )
    @app_commands.describe(
        mapa="Nombre del mapa a vigilar (ej: Fjordur)",
        estado="Activar (on) o desactivar (off) la alarma",
    )
    @app_commands.choices(
        estado=[
            app_commands.Choice(name="Encendido", value="on"),
            app_commands.Choice(name="Apagado", value="off"),
        ]
    )
    @app_commands.autocomplete(mapa=mapa_autocomplete)
    async def alarma(self, interaction: discord.Interaction, mapa: str, estado: str):
        await interaction.response.defer(ephemeral=True)
        user_id = interaction.user.id
        guild_id = interaction.guild_id
        channel_id = interaction.channel_id
        lang = await resolve_lang(self.bot, guild_id, "command", user_id)

        try:
            servers = await get_guild_servers(self.bot, guild_id)
            if not servers:
                await interaction.followup.send(t("common.no_servers", lang), ephemeral=True)
                return

            if mapa not in servers:
                await interaction.followup.send(t("alarm.cmd.map_not_found", lang, map=mapa), ephemeral=True)
                return

            db = self.bot.db
            if estado == "off":
                await db.execute(
                    "DELETE FROM map_alarms WHERE guild_id = ? AND user_id = ? AND map_name = ?",
                    (guild_id, user_id, mapa),
                )
                await db.commit()
                await interaction.followup.send(t("alarm.cmd.off", lang, map=mapa), ephemeral=True)
            else:
                await db.execute(
                    "INSERT OR REPLACE INTO map_alarms (guild_id, user_id, map_name, channel_id) VALUES (?, ?, ?, ?)",
                    (guild_id, user_id, mapa, channel_id),
                )
                await db.commit()
                await interaction.followup.send(t("alarm.cmd.on", lang, map=mapa), ephemeral=True)
        except Exception as e:
            logger.error(f"Error en comando /alarma: {e}")
            await interaction.followup.send(t("alarm.cmd.error", lang, err=e), ephemeral=True)

    @alarma_grp.command(
        name="panel",
        description="Abre el panel interactivo rápido de tus alarmas de intrusos.",
    )
    async def alarmas(self, interaction: discord.Interaction):
        servers = await get_guild_servers(self.bot, interaction.guild_id)
        if not servers:
            cmd_lang = await resolve_lang(self.bot, interaction.guild_id, "command", interaction.user.id)
            await interaction.response.send_message(t("common.no_servers", cmd_lang), ephemeral=True)
            return

        server_names = list(servers.keys())
        embed = await build_alarmas_embed(self.bot, interaction.guild_id)
        # Panel compartido: el Select queda neutro (todos los mapas ⚪).
        # Cada usuario gestiona sus alarmas individualmente vía ephemeral.
        lang = await resolve_lang(self.bot, interaction.guild_id, "periodic")
        view = AlarmasPanelView(self.bot, server_names, lang=lang)

        # NO efímero — debe ser visible para toda la tribu.
        await interaction.response.send_message(embed=embed, view=view, ephemeral=False)

    @tasks.loop(minutes=1)
    async def check_alarms_loop(self):
        """Comprueba intrusos en los mapas vigilados.

        Usa ``query_all_servers``, cuya caché comparten Status y K4Ultra. Antes leía
        ``server_status_cache``, que solo se rellena si el servidor tiene un panel
        ``/status cluster``: sin él, las alarmas no avisaban nunca.
        """
        await self.bot.wait_until_ready()

        try:
            db = self.bot.db

            watched_maps = await db.fetchall("SELECT DISTINCT guild_id, map_name FROM map_alarms")
            if not watched_maps:
                return

            # Una consulta por guild, solo con sus mapas vigilados y aún configurados.
            maps_by_guild: dict[int, list[str]] = {}
            for row in watched_maps:
                maps_by_guild.setdefault(row["guild_id"], []).append(row["map_name"])

            status_by_map: dict[tuple[int, str], dict] = {}
            for guild_id, maps in maps_by_guild.items():
                if bot_left_guild(self.bot, guild_id):
                    continue
                try:
                    servers = await get_guild_servers(self.bot, guild_id)
                    watched = {m: servers[m] for m in maps if m in servers}
                    if watched:
                        results = await server_status.query_all_servers(self.bot, guild_id, watched)
                        status_by_map.update({(guild_id, m): r for m, r in results.items()})
                except Exception as e:
                    logger.error(f"[Alarma] Error consultando los mapas del guild {guild_id}: {e}")

            for row in watched_maps:
                guild_id = row["guild_id"]
                map_name = row["map_name"]

                status = status_by_map.get((guild_id, map_name))
                # Servidor caído o mapa ya no configurado: se conserva el último estado
                # conocido, para no avisar de todos otra vez cuando vuelva.
                if status is None or status.get("error"):
                    continue

                try:
                    game_mode = await get_game_mode(self.bot, guild_id)

                    if game_mode == GAME_ASA:
                        current_count = status["player_count"]
                        prev_row = await db.fetchone(
                            "SELECT players_json FROM map_last_players WHERE guild_id = ? AND map_name = ?",
                            (guild_id, map_name),
                        )
                        prev_count = 0
                        if prev_row:
                            try:
                                prev_data = json.loads(prev_row["players_json"])
                                if isinstance(prev_data, dict):
                                    prev_count = prev_data.get("count", 0)
                            except (json.JSONDecodeError, TypeError):
                                pass

                        if current_count > prev_count:
                            delta = current_count - prev_count
                            alert_targets = await db.fetchall(
                                "SELECT user_id FROM map_alarms WHERE guild_id = ? AND map_name = ?",
                                (guild_id, map_name),
                            )
                            for target in alert_targets:
                                await _deliver_population_alert(
                                    self.bot, guild_id, target["user_id"], map_name, delta, current_count
                                )

                        await db.execute(
                            "INSERT OR REPLACE INTO map_last_players (guild_id, map_name, players_json) VALUES (?, ?, ?)",
                            (guild_id, map_name, json.dumps({"count": current_count})),
                        )
                        await db.commit()

                    else:
                        # Nombres conectados ahora. Se usa Counter (no set) para
                        # distinguir jugadores distintos que comparten Steam name (caso clásico:
                        # varios "123" o "bob" online a la vez). Si el contador de un nombre
                        # SUBE entre dos ticks, hay un nuevo jugador con ese mismo nombre y la
                        # alarma debe dispararse.
                        current_counter: Counter[str] = Counter(
                            p["name"] for p in status["players"] if p["name"]
                        )

                        # Obtener estado anterior — convertimos la lista (con duplicados
                        # preservados) a Counter para hacer la resta multi-conjunto.
                        prev_row = await db.fetchone(
                            "SELECT players_json FROM map_last_players WHERE guild_id = ? AND map_name = ?",
                            (guild_id, map_name),
                        )
                        if prev_row:
                            try:
                                prev_counter = Counter(json.loads(prev_row["players_json"]))
                            except (json.JSONDecodeError, TypeError):
                                prev_counter = Counter()
                        else:
                            prev_counter = Counter()

                        # Counter - Counter solo conserva claves con delta positivo.
                        diff = current_counter - prev_counter
                        new_entries = set(diff.keys())

                        if new_entries:
                            # Set de "confiables": tribu propia + tribus aliadas.
                            trusted_members = await _get_trusted_members(self.bot, guild_id)

                            intruders: list[str] = []
                            for name in new_entries:
                                # Ignorar miembros de la tribu propia o tribus aliadas
                                if name.lower() in trusted_members:
                                    continue

                                # Comprobar si es un personaje registrado de la tribu
                                check_row = await db.fetchone(
                                    """SELECT 1 FROM tribe_characters
                                       WHERE guild_id = ? AND (LOWER(character_name) = LOWER(?) OR LOWER(player_name) = LOWER(?))""",
                                    (guild_id, name, name),
                                )
                                if not check_row:
                                    intruders.append(name)

                            if intruders:
                                alert_targets = await db.fetchall(
                                    "SELECT user_id FROM map_alarms WHERE guild_id = ? AND map_name = ?",
                                    (guild_id, map_name),
                                )

                                # DM por usuario con mensaje-resumen agrupado (ver
                                # _deliver_intruder_alert): si hay una alerta reciente
                                # se edita añadiendo a la lista en vez de spamear.
                                for target in alert_targets:
                                    await _deliver_intruder_alert(
                                        self.bot, guild_id, target["user_id"], map_name, intruders
                                    )

                        # Actualizar el estado anterior. Serializamos como lista con duplicados
                        # expandidos (Counter.elements()) para que el siguiente tick pueda
                        # detectar incrementos de cuenta en nombres repetidos.
                        await db.execute(
                            "INSERT OR REPLACE INTO map_last_players (guild_id, map_name, players_json) VALUES (?, ?, ?)",
                            (
                                guild_id,
                                map_name,
                                json.dumps(list(current_counter.elements())),
                            ),
                        )
                        await db.commit()

                except Exception as e:
                    logger.error(f"[Alarma] Error procesando alarma para {map_name} (Guild {guild_id}): {e}")

        except Exception as e:
            logger.error(f"[Alarma] Error general en check_alarms_loop: {e}")


async def setup(bot):
    # Tablas map_alarms y map_last_players creadas en db/schema.py.
    await bot.add_cog(Alarma(bot))
