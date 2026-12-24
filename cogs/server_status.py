import asyncio
import logging

import a2s
import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.embeds import DESC_LIMIT, clip_lines, text_len
from utils.guilds import bot_left_guild
from utils.i18n import GAME_ASA, get_game_mode, resolve_lang, t
from utils.parsing import parse_battlemetrics

# Configuración de Logging
logger = logging.getLogger("ArkTribeBot")


async def get_guild_servers(bot, guild_id: int) -> dict:
    """Recupera el diccionario de servidores configurados para un Guild desde la Base de Datos.

    Usa la conexión persistente (``bot.db``) si está disponible. Mantiene fallback a
    conexión efímera para escenarios excepcionales (ej. tests que no inicializan bot.db).
    """
    if getattr(bot, "db", None) is not None:
        row = await bot.db.fetchone(
            "SELECT battlemetrics_urls FROM guild_config WHERE guild_id = ?",
            (guild_id,),
        )
    else:
        async with aiosqlite.connect(bot.db_name) as db:
            c = await db.execute(
                "SELECT battlemetrics_urls FROM guild_config WHERE guild_id = ?",
                (guild_id,),
            )
            row = await c.fetchone()
    if row and row[0]:
        return parse_battlemetrics(row[0])
    return {}


# --- CACHÉ COMPARTIDO DE CONSULTAS A2S ---
# Evita consultas duplicadas cuando server_status y k4ultra sondean en el mismo ciclo.
import time as _time  # noqa: E402  (separación deliberada para agrupar el módulo de caché)

_a2s_cache = {}  # {(guild_id, map_name): {"info": ..., "players": [...], "ts": float}}
# TTL: 90 s — algo menor que el ciclo de status_loop (120 s) y mayor que el de
# k4ultra/global_status (60 s) para que el segundo loop del minuto reutilice el
# resultado de red del primero sin volver a consultar A2S.
_A2S_CACHE_TTL = 90  # segundos

_a2s_semaphore = asyncio.Semaphore(5)


# --- ESPERA PARA SERVIDORES CAÍDOS ---
# Un servidor que no contesta a A2S se reconsultaba en cada ronda (4 s de espera
# ocupando el semáforo). Tras varios fallos SEGUIDOS se deja de consultar durante
# un rato y se sigue mostrando como caído con su último error. La espera empieza
# corta y crece: un reinicio diario del servidor (5-10 min) se recupera enseguida y
# solo los que llevan mucho caídos llegan a 30 min. Un fallo suelto no activa la
# espera. Al volver a responder, recupera el ritmo normal.
# La clave es la dirección (ip, port): si dos guilds comparten servidor, comparten estado.
FAILS_BEFORE_BACKOFF = 3
BACKOFF_STEPS_S = (2 * 60, 5 * 60, 5 * 60, 10 * 60, 15 * 60, 30 * 60)

_down_servers: dict[
    tuple[str, int], dict
] = {}  # {(ip, port): {"fails": int, "next_try": float, "error": str}}


def _backoff_error(ip: str, port: int) -> str | None:
    """Último error del servidor si está en espera (no toca consultarlo), o None."""
    state = _down_servers.get((ip, port))
    if state and state["fails"] >= FAILS_BEFORE_BACKOFF and _time.time() < state["next_try"]:
        return state["error"]
    return None


def _record_success(ip: str, port: int) -> None:
    if _down_servers.pop((ip, port), None):
        logger.info(f"[A2S] {ip}:{port} vuelve a responder; sale de la espera.")


def _record_failure(ip: str, port: int, error: str) -> None:
    state = _down_servers.setdefault((ip, port), {"fails": 0, "next_try": 0.0, "error": error})
    state["fails"] += 1
    state["error"] = error
    if state["fails"] >= FAILS_BEFORE_BACKOFF:
        step = min(state["fails"] - FAILS_BEFORE_BACKOFF, len(BACKOFF_STEPS_S) - 1)
        state["next_try"] = _time.time() + BACKOFF_STEPS_S[step]
        if state["fails"] == FAILS_BEFORE_BACKOFF:
            logger.info(
                f"[A2S] {ip}:{port} sin respuesta {state['fails']} veces seguidas; "
                f"se reintentará con esperas de {BACKOFF_STEPS_S[0] // 60} a "
                f"{BACKOFF_STEPS_S[-1] // 60} min."
            )


async def _fetch_single_server(name: str, ip: str, port: int, game_mode: str = None):
    """Consulta A2S de un solo servidor con semáforo global."""
    async with _a2s_semaphore:
        address = (ip, port)
        info = await asyncio.wait_for(asyncio.to_thread(a2s.info, address), timeout=4.0)
        if game_mode == GAME_ASA:
            players = []
        else:
            players = await asyncio.wait_for(asyncio.to_thread(a2s.players, address), timeout=4.0)
        return info, players


async def _query_server(name: str, ip: str, port: int, game_mode: str = None, *, manual: bool = False):
    """Consulta un servidor respetando la espera de servidores caídos.

    ``manual=True`` (comando pedido por un usuario) consulta siempre, esté o no en
    espera. Lanza la excepción de la consulta si falla; si el servidor está en
    espera y no es manual, lanza ``ConnectionError`` con su último error sin consultar.
    """
    if not manual:
        last_error = _backoff_error(ip, port)
        if last_error is not None:
            raise ConnectionError(last_error)
    try:
        result = await _fetch_single_server(name, ip, port, game_mode)
    except Exception as e:
        # str(TimeoutError()) es "": sin el nombre de la clase el error sería falsy.
        _record_failure(ip, port, str(e) or type(e).__name__)
        raise
    _record_success(ip, port)
    return result


async def query_all_servers(bot, guild_id: int, servers: dict = None) -> dict:
    """Consulta A2S centralizada con caché de corta vida (``_A2S_CACHE_TTL``).

    Devuelve un dict {map_name: {"info": a2s.Info, "players": [{"name": str, "duration": float}], "error": str|None}}.
    Si la consulta de un mapa está en caché y es reciente, se reutiliza. Los servidores
    en espera por caídas repetidas no se consultan y salen con su último ``error``.
    """
    if servers is None:
        servers = await get_guild_servers(bot, guild_id)

    now = _time.time()
    results = {}
    to_fetch = {}

    # 1. Comprobar caché para cada servidor
    for name, (ip, port) in servers.items():
        key = (guild_id, name)
        cached = _a2s_cache.get(key)
        if cached and (now - cached["ts"]) < _A2S_CACHE_TTL:
            results[name] = cached["data"]
        else:
            to_fetch[name] = (ip, port)

    game_mode = await get_game_mode(bot, guild_id)

    # 2. Consultar solo los que no están en caché
    if to_fetch:

        async def _query_one(map_name, ip, port):
            try:
                info, players = await _query_server(map_name, ip, port, game_mode)

                if game_mode == GAME_ASA:
                    valid = []
                    p_count = info.player_count
                else:
                    valid = [{"name": p.name.strip(), "duration": p.duration} for p in players if p.name]
                    p_count = len(valid)

                return map_name, {
                    "info": info,
                    "players": valid,
                    "address": f"{ip}:{port}",
                    "ping": int(info.ping * 1000),
                    "player_count": p_count,
                    "max_players": info.max_players,
                    "error": None,
                }
            except Exception as e:
                # str(TimeoutError()) es "" → sin el nombre de la clase, el error
                # sería falsy y el servidor caído se trataría como online (y en
                # ASA rompía el guardado de la caché con KeyError 'player_count').
                err = str(e) or type(e).__name__
                return map_name, {"info": None, "players": [], "error": err, "address": f"{ip}:{port}"}

        tasks = [_query_one(n, ip, port) for n, (ip, port) in to_fetch.items()]
        fetched = await asyncio.gather(*tasks)

        for map_name, data in fetched:
            results[map_name] = data
            _a2s_cache[(guild_id, map_name)] = {"data": data, "ts": _time.time()}

    return results


class ServerStatus(commands.Cog):
    # Grupo unificado de estado (antes /status, /status_online, /status_permanente).
    status_grp = app_commands.Group(name="status", description="Estado de los servidores del clúster.")

    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.status_loop.start()
        self.global_status_loop.start()

    async def setup_dashboard(self, guild_id: int, channel: discord.TextChannel):
        """Inicializa el dashboard interactivo de Estado de Servidores."""
        import asyncio

        from cogs.management import get_info_texts

        info_lang = await resolve_lang(self.bot, guild_id, "periodic")
        info_embed = discord.Embed(
            description=get_info_texts(info_lang)["status"],
            color=discord.Color.from_rgb(43, 45, 49),
        )
        await channel.send(embed=info_embed)

        embed = discord.Embed(
            title="🔍 Monitorizando Servidores...",
            description="El bot contactará con los servidores en el próximo ciclo de actualización.",
            color=discord.Color.orange(),
        )
        msg = await channel.send(embed=embed)
        await asyncio.sleep(0.5)

        await self.bot.db.execute(
            "INSERT INTO status_online_messages (guild_id, channel_id, message_id) VALUES (?, ?, ?)",
            (guild_id, channel.id, msg.id),
        )
        await self.bot.db.commit()

    def cog_unload(self):
        self.status_loop.cancel()
        self.global_status_loop.cancel()

    async def get_server_embed(self, server_name: str, servers: dict, guild_id: int, *, manual: bool = False):
        """Genera el Embed con el estado del servidor.

        ``manual=True`` para comandos pedidos por un usuario: consulta aunque el
        servidor esté en espera por caídas repetidas.
        """
        if server_name not in servers:
            return None

        ip, port = servers[server_name]

        game_mode = await get_game_mode(self.bot, guild_id)

        try:
            info, players = await _query_server(server_name, ip, port, game_mode, manual=manual)

            if game_mode == GAME_ASA:
                p_count = info.player_count
                player_list = f"👥 {p_count} jugadores"
            else:
                valid_players = [p.name for p in players if getattr(p, "name", None)]
                p_count = len(valid_players)
                player_list = ", ".join(valid_players)
                if p_count == 0:
                    player_list = "Nadie conectado."

            ping_ms = int(info.ping * 1000)

            embed = discord.Embed(title=f"🦖 Estado: {server_name}", color=discord.Color.green())
            embed.add_field(name="Mapa", value=info.map_name, inline=True)

            if len(player_list) > 1000:
                player_list = player_list[:1000] + "..."

            embed.add_field(name="Jugadores", value=f"{p_count}/{info.max_players}", inline=True)
            embed.add_field(name="Ping", value=f"{ping_ms}ms", inline=True)
            embed.add_field(name="IP", value=f"`{ip}:{port}`", inline=False)

            embed.add_field(name="Conectados", value=f"```{player_list}```", inline=False)
            embed.set_footer(text="Actualizado automáticamente cada 2 minutos.")
            return embed

        except Exception as e:
            embed = discord.Embed(
                title=f"⚠️ Error: {server_name}",
                description=f"No se pudo conectar.\n`{str(e) or type(e).__name__}`",
                color=discord.Color.red(),
            )
            embed.set_footer(text="Se reintentará en 5 minutos.")
            return embed

    async def status_mapa_autocomplete(self, interaction: discord.Interaction, current: str):
        """Autocomplete dinámico basado en los servidores configurados en el Guild."""
        servers = await get_guild_servers(self.bot, interaction.guild_id)
        return [
            app_commands.Choice(name=name, value=name)
            for name in servers.keys()
            if current.lower() in name.lower()
        ][:25]

    @status_grp.command(
        name="mapa",
        description="Muestra el estado de un servidor de ARK (consulta única).",
    )
    @app_commands.describe(mapa="Selecciona el servidor/mapa a consultar")
    @app_commands.autocomplete(mapa=status_mapa_autocomplete)
    async def status(self, interaction: discord.Interaction, mapa: str):
        await interaction.response.defer(ephemeral=True)
        lang = await resolve_lang(self.bot, interaction.guild_id, "command", interaction.user.id)
        servers = await get_guild_servers(self.bot, interaction.guild_id)
        embed = await self.get_server_embed(mapa, servers, interaction.guild_id, manual=True)
        if embed:
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.followup.send(t("status.cmd.not_configured", lang), ephemeral=True)

    @status_grp.command(
        name="fijar",
        description="Crea un mensaje que se actualiza cada 2 minutos con el estado.",
    )
    @app_commands.describe(mapa="Selecciona el servidor/mapa para monitorizar")
    @app_commands.autocomplete(mapa=status_mapa_autocomplete)
    async def status_permanente(self, interaction: discord.Interaction, mapa: str):
        lang = await resolve_lang(self.bot, interaction.guild_id, "command", interaction.user.id)
        if not await interaction.client.is_authorized_admin(interaction):
            await interaction.response.send_message(t("common.denied", lang), ephemeral=True)
            return

        await interaction.response.defer()
        servers = await get_guild_servers(self.bot, interaction.guild_id)
        embed = await self.get_server_embed(mapa, servers, interaction.guild_id, manual=True)
        if not embed:
            await interaction.followup.send(t("status.cmd.gen_error", lang), ephemeral=True)
            return

        # Envío del mensaje inicial
        message = await interaction.followup.send(embed=embed)

        # Persistencia del mensaje en Base de Datos
        await self.bot.db.execute(
            "INSERT INTO status_messages (guild_id, channel_id, message_id, map_name) VALUES (?, ?, ?, ?)",
            (interaction.guild_id, interaction.channel_id, message.id, mapa),
        )
        await self.bot.db.commit()

    @tasks.loop(minutes=2)
    async def status_loop(self):
        """Tarea en segundo plano que actualiza los mensajes registrados."""
        # Espera de inicialización completa del bot
        await self.bot.wait_until_ready()

        messages_to_remove: list[int] = []
        db = self.bot.db
        rows = await db.fetchall("SELECT id, guild_id, channel_id, message_id, map_name FROM status_messages")

        for row in rows:
            row_id = row["id"]
            guild_id = row["guild_id"]
            channel_id = row["channel_id"]
            message_id = row["message_id"]
            map_name = row["map_name"]

            # Guild del que el bot ya salió: no se consulta ni se borra su registro.
            if bot_left_guild(self.bot, guild_id):
                continue

            try:
                # Carga dinámica de servidores configurados para este Guild
                servers = await get_guild_servers(self.bot, guild_id)
                channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
                if not channel:
                    logger.warning(
                        f"Canal {channel_id} no encontrado. Eliminando mensaje persistente {row_id}."
                    )
                    messages_to_remove.append(row_id)
                    continue

                message = await channel.fetch_message(message_id)
                new_embed = await self.get_server_embed(map_name, servers, guild_id)

                if new_embed:
                    await message.edit(embed=new_embed)
                    logger.info(f"Actualizado estado de {map_name} en mensaje {message_id}")

            except discord.NotFound:
                # Intercepción: El mensaje fue eliminado manualmente de Discord
                logger.warning(f"Mensaje {message_id} no encontrado. Eliminando de DB.")
                messages_to_remove.append(row_id)
            except discord.Forbidden:
                logger.error(f"Sin permiso para editar mensaje {message_id} en canal {channel_id}.")
            except Exception as e:
                logger.error(f"Error actualizando mensaje {row_id}: {e}")

        # Purgado de registros inválidos en Base de Datos
        if messages_to_remove:
            for msg_id in messages_to_remove:
                await db.execute("DELETE FROM status_messages WHERE id = ?", (msg_id,))
            await db.commit()

    async def get_global_status_embed(self, guild_id: int, servers: dict):
        """Genera un Embed unificado para todos los servidores del Guild, ordenado por jugadores."""
        lang = await resolve_lang(self.bot, guild_id, "periodic")
        embed = discord.Embed(title=t("status.title", lang), color=discord.Color.from_rgb(0, 120, 255))

        if not servers:
            embed.description = t("status.no_servers", lang)
            return embed

        # Consulta A2S centralizada (compartida con K4Ultra)
        raw_results = await query_all_servers(self.bot, guild_id, servers)
        game_mode = await get_game_mode(self.bot, guild_id)

        # Guardar en caché de DB (usa la conexión persistente compartida).
        try:
            db = self.bot.db
            for name, res in raw_results.items():
                if not res.get("error"):
                    if game_mode == GAME_ASA:
                        player_names = t("status.player_count_only", lang, count=res["player_count"])
                    else:
                        player_names = ", ".join([p["name"] for p in res["players"]])
                        if not player_names:
                            player_names = t("status.nobody", lang)
                    await db.execute(
                        """INSERT OR REPLACE INTO server_status_cache
                           (guild_id, server_name, ip_port, ping, player_count, player_names, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
                        (
                            guild_id,
                            name,
                            res.get("address"),
                            res.get("ping"),
                            res.get("player_count"),
                            player_names,
                        ),
                    )
            await db.commit()
        except Exception as e:
            logger.error(f"Error guardando caché de status: {e}")

        populated_servers = []
        empty_servers = []
        offline_servers = []

        total_players = 0
        total_max = 0

        for name, res in raw_results.items():
            if res.get("error"):
                offline_servers.append({"name": name, "error": res["error"]})
            else:
                p_count = res.get("player_count", 0)
                total_players += p_count
                total_max += res.get("max_players", 0)

                if game_mode == GAME_ASA:
                    player_list = t("status.player_count_only", lang, count=p_count)
                else:
                    player_list = ", ".join([p["name"] for p in res["players"]])
                    if not player_list:
                        player_list = t("status.nobody", lang)

                entry = {
                    "name": name,
                    "players": p_count,
                    "max_players": res.get("max_players", 0),
                    "list": player_list,
                    "ping": res.get("ping", 0),
                }

                if p_count > 0:
                    populated_servers.append(entry)
                else:
                    empty_servers.append(entry)

        # Clasificación de servidores activos por afluencia de jugadores (Descendente)
        populated_servers.sort(key=lambda x: x["players"], reverse=True)

        # Cabecera con badges (estilo Blacklist/Scouting).
        # Barra de ocupación visual del cluster (10 segmentos).
        if total_max > 0:
            ratio = total_players / total_max
            filled = min(10, max(0, int(round(ratio * 10))))
            occupancy_bar = "█" * filled + "░" * (10 - filled)
            occupancy_text = f"`{occupancy_bar}` `{total_players}/{total_max}` ({int(ratio * 100)}%)"
        else:
            occupancy_text = t("status.no_data", lang)

        # Con muchos jugadores, los nombres no caben en el límite de Discord: se recorta
        # por igual la lista de cada mapa (en último caso, se queda solo el contador).
        for cap in (1000, 600, 400, 250, 150, 80, 0):
            lines = self._status_lines(
                lang, occupancy_text, populated_servers, empty_servers, offline_servers, cap
            )
            if text_len(lines) <= DESC_LIMIT:
                break
        lines = clip_lines(lines, DESC_LIMIT, lambda n: "…")

        embed.description = "\n".join(lines).strip()
        embed.set_footer(text=t("status.footer", lang))
        return embed

    @staticmethod
    def _status_lines(
        lang: str, occupancy_text: str, populated: list, empty: list, offline: list, names_cap: int
    ) -> list[str]:
        """Líneas del panel, con como mucho ``names_cap`` caracteres de nombres por mapa."""
        lines = [
            t("status.total_players", lang, occupancy=occupancy_text),
            t("status.badges", lang, pop=len(populated), empty=len(empty), off=len(offline)),
            "",
        ]

        # 1. Servidores Poblados.
        if populated:
            lines.append(t("status.section.active", lang))
            for s in populated:
                lines.append(
                    f"**{s['name']}**  ·  👥 `{s['players']}/{s['max_players']}`  ·  📶 `{s['ping']}ms`"
                )
                if names_cap:
                    names = s["list"]
                    if len(names) > names_cap:
                        names = names[:names_cap] + "..."
                    lines.append(f"```{names}```")
            lines.append("")

        # 2. Servidores Vacíos.
        if empty:
            lines.append(t("status.section.empty", lang))
            for s in empty:
                lines.append(f"🔸 **{s['name']}**  ·  📶 `{s['ping']}ms`")
            lines.append("")

        # 3. Servidores Inactivos.
        if offline:
            lines.append(t("status.section.offline", lang))
            for s in offline:
                lines.append(f"❌ **{s['name']}**  ·  *{s['error'][:150]}*")
            lines.append("")

        return lines

    @status_grp.command(
        name="cluster",
        description="Muestra todos los servidores, jugadores y nombres, actualizándose cada 2 mins.",
    )
    async def status_online(self, interaction: discord.Interaction):
        lang = await resolve_lang(self.bot, interaction.guild_id, "command", interaction.user.id)
        if not await interaction.client.is_authorized_admin(interaction):
            await interaction.response.send_message(t("common.denied", lang), ephemeral=True)
            return

        await interaction.response.defer()

        servers = await get_guild_servers(self.bot, interaction.guild_id)
        embed = await self.get_global_status_embed(interaction.guild_id, servers)
        message = await interaction.followup.send(embed=embed)

        await self.bot.db.execute(
            "INSERT INTO status_online_messages (guild_id, channel_id, message_id) VALUES (?, ?, ?)",
            (interaction.guild_id, interaction.channel_id, message.id),
        )
        await self.bot.db.commit()

    @tasks.loop(minutes=1)
    async def global_status_loop(self):
        await self.bot.wait_until_ready()

        import time

        current_minute = int(time.time() // 60)

        messages_to_remove: list[int] = []
        db = self.bot.db

        # Extraer las configuraciones de intervalo por guild
        cfg_rows = await db.fetchall("SELECT guild_id, update_interval FROM guild_config")
        guild_configs = {r["guild_id"]: r["update_interval"] or 2 for r in cfg_rows}

        rows = await db.fetchall("SELECT id, guild_id, channel_id, message_id FROM status_online_messages")
        if not rows:
            return

        # Filtrar qué guilds deben actualizarse en base al minuto actual y su intervalo
        guilds_to_update: set[int] = set()
        active_rows = []
        for row in rows:
            g_id = row["guild_id"]
            # Guild del que el bot ya salió: no se consulta ni se borra su registro.
            if bot_left_guild(self.bot, g_id):
                continue
            interval = guild_configs.get(g_id, 2)
            if current_minute % interval == 0:
                guilds_to_update.add(g_id)
                active_rows.append(row)

        if not active_rows:
            return

        # Generar un embed por Guild, agrupando los mensajes
        guild_embeds: dict[int, discord.Embed] = {}
        for guild_id in guilds_to_update:
            # Un fallo en un guild no debe parar el loop: también alimenta las alarmas.
            try:
                servers = await get_guild_servers(self.bot, guild_id)
                guild_embeds[guild_id] = await self.get_global_status_embed(guild_id, servers)
            except Exception as e:
                logger.error(f"[Status] Error generando el panel del guild {guild_id}: {e}", exc_info=True)

        for row in active_rows:
            row_id = row["id"]
            guild_id = row["guild_id"]
            channel_id = row["channel_id"]
            message_id = row["message_id"]

            try:
                channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
                if not channel:
                    messages_to_remove.append(row_id)
                    continue

                message = await channel.fetch_message(message_id)
                new_embed = guild_embeds.get(guild_id)

                if new_embed:
                    # Marca de tiempo de actualización para transparencia
                    from datetime import datetime

                    now_str = datetime.now().strftime("%H:%M:%S")
                    new_embed.set_footer(text=f"Actualizado cada 2 min • Última vez: {now_str}")
                    await message.edit(embed=new_embed)

            except discord.NotFound:
                messages_to_remove.append(row_id)
            except discord.Forbidden as e:
                logger.debug(f"[Status] Sin permiso editando mensaje {message_id}: {e}")
            except Exception as e:
                logger.error(f"Error actualizando global status mensaje {row_id}: {e}")

        if messages_to_remove:
            for msg_id in messages_to_remove:
                await db.execute("DELETE FROM status_online_messages WHERE id = ?", (msg_id,))
            await db.commit()


async def setup(bot):
    await bot.add_cog(ServerStatus(bot))
