"""Alarmas sin panel, paneles largos, radares repetidos, mutaciones y puntos diarios."""

import json
import logging
import os
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import discord
import pytest

import cogs.alarma as alarma
import cogs.breeding as breeding
import cogs.server_status as ss
from cogs.breeding import (
    DINOS_PER_PAGE,
    Breeding,
    BreedingDashboardView,
    StatSelectView,
    build_breeding_embed,
    import_logged_mutations,
)
from cogs.daily_points import DailyPoints
from cogs.k4ultra.cog import K4Ultra
from cogs.k4ultra.embeds import generate_k4ultra_embed
from utils.embeds import clip_lines
from utils.i18n import GAME_ASA

DISCORD_LIMIT = 4096


@pytest.fixture
async def bot(mock_bot, mocker):
    await mock_bot.init_mock_db()
    mocker.patch.object(mock_bot, "wait_until_ready", mocker.AsyncMock())
    mocker.patch.object(mock_bot, "is_ready", return_value=True)
    mocker.patch.object(mock_bot, "get_guild", return_value=object())
    await mock_bot.db.execute(
        "INSERT INTO guild_config (guild_id, battlemetrics_urls) VALUES (1, 'Fjo|1.1.1.1:1;Rag|1.1.1.1:2')"
    )
    await mock_bot.db.commit()
    return mock_bot


def _http_error(cls, status):
    return cls(SimpleNamespace(status=status, reason="x"), "x")


# --- Alarmas ---


@pytest.fixture
async def alarms(bot, mocker):
    """Alarma sobre Fjo y SIN panel de estado. ``run(datos)`` ejecuta una ronda."""
    await bot.db.execute("INSERT INTO map_alarms (guild_id, user_id, map_name) VALUES (1, 7, 'Fjo')")
    await bot.db.commit()
    query = mocker.patch.object(ss, "query_all_servers", mocker.AsyncMock())
    intruder = mocker.patch.object(alarma, "_deliver_intruder_alert", mocker.AsyncMock())
    population = mocker.patch.object(alarma, "_deliver_population_alert", mocker.AsyncMock())
    error_log = mocker.patch.object(alarma.logger, "error")
    cog = alarma.Alarma(bot)

    async def run(*names, error=None, count=None):
        data = {"error": error, "players": [{"name": n, "duration": 1} for n in names]}
        if not error:
            data["player_count"] = len(names) if count is None else count
        query.return_value = {"Fjo": data}
        await cog.check_alarms_loop.coro(cog)
        error_log.assert_not_called()

    return SimpleNamespace(run=run, query=query, intruder=intruder, population=population, bot=bot)


async def test_alarm_works_without_status_panel(alarms):
    await alarms.run("Malo, el grande")  # las comas forman parte del nombre
    assert alarms.intruder.await_args.args[1:] == (1, 7, "Fjo", ["Malo, el grande"])
    await alarms.run("Malo, el grande")
    assert alarms.intruder.await_count == 1
    # Solo se consulta el mapa vigilado.
    assert list(alarms.query.await_args.args[2]) == ["Fjo"]


async def test_alarm_server_down_keeps_known_players(alarms):
    await alarms.run("Malo")
    await alarms.run(error="TimeoutError")
    await alarms.run("Malo")
    assert alarms.intruder.await_count == 1


async def test_alarm_asa_uses_player_count(alarms):
    await alarms.bot.db.execute("UPDATE guild_config SET game_mode = ?", (GAME_ASA,))
    await alarms.run(count=2)
    await alarms.run(count=2)
    assert alarms.population.await_count == 1
    assert alarms.population.await_args.args[3:] == ("Fjo", 2, 2)


async def test_alarm_map_removed_or_guild_left_is_ignored(alarms, mocker):
    await alarms.bot.db.execute("UPDATE map_alarms SET map_name = 'Borrado'")
    await alarms.run("Malo")
    await alarms.bot.db.execute("UPDATE map_alarms SET map_name = 'Fjo'")
    mocker.patch.object(alarms.bot, "get_guild", return_value=None)
    await alarms.run("Malo")
    alarms.query.assert_not_awaited()
    alarms.intruder.assert_not_awaited()


# --- Límite de Discord ---


def test_clip_lines():
    lines = ["a" * 10] * 10
    assert clip_lines(lines, 110, str) == lines
    clipped = clip_lines(lines, 50, lambda n: f"+{n}")
    assert clipped[-1] == f"+{10 - (len(clipped) - 1)}"
    assert len("\n".join(clipped)) <= 50


async def _fill_radar(bot, online, name):
    for i in range(online):
        player = name.format(i)
        await bot.db.execute(
            "INSERT INTO k4ultra_sessions (guild_id, player_name, map_name, start_time, is_active) "
            "VALUES (1, ?, 'Crystal Isles', '2026-12-24 10:00:00', 1)",
            (player,),
        )
        for m in ("Crystal Isles", "Fjordur", "Ragnarok", "Valguero", "Lost Island"):
            await bot.db.execute(
                "INSERT INTO k4ultra_playtime (guild_id, player_name, map_name, total_minutes) VALUES (1, ?, ?, 90)",
                (player, m),
            )


@pytest.mark.parametrize(
    "name", ["Jugador {}", "Nombre larguisimo de Steam con 60 letras o puede que mas {:03d}"]
)
async def test_radar_fits_with_many_players(bot, name):
    await _fill_radar(bot, 80, name)
    pages, top, _ = await generate_k4ultra_embed(bot, 1, "radar")
    assert all(len(p.description) <= DISCORD_LIMIT for p in pages)
    assert "más en línea" in pages[0].description
    # Nadie desaparece del ranking al repartirlo en páginas.
    ranking = "\n".join(p.description.split("TOP JUGADORES")[1] for p in pages)
    assert all(f"**{p}**" in ranking for p in top) and len(top) == 50


async def test_radar_small_keeps_same_layout(bot):
    await _fill_radar(bot, 13, "J{}")
    pages, _, _ = await generate_k4ultra_embed(bot, 1, "radar")
    assert len(pages) == 2
    assert pages[0].description.count("⏱️ `") == 12
    assert "más en línea" not in pages[0].description


async def test_tribes_panel_fits(bot):
    for i in range(15):
        members = json.dumps([f"Miembro numero {i}-{j}" for j in range(60)])
        await bot.db.execute(
            "INSERT INTO k4ultra_fixed_tribes (guild_id, name, members_json) VALUES (1, ?, ?)",
            (f"T{i}", members),
        )
    pages, _, _ = await generate_k4ultra_embed(bot, 1, "tribus")
    assert len(pages[0].description) <= DISCORD_LIMIT
    assert "/tribu lista" in pages[0].description and "…(+" in pages[0].description


@pytest.mark.parametrize("maps, players", [(3, 5), (13, 70), (60, 70)])
async def test_status_panel_fits(bot, mocker, maps, players):
    data = {
        f"Mapa{i}": {
            "error": None,
            "players": [{"name": f"Jugador numero {p}", "duration": 1} for p in range(players)],
            "player_count": players,
            "max_players": 70,
            "ping": 30,
            "address": "x",
        }
        for i in range(maps)
    }
    data["Caido"] = {"error": "E" * 900, "players": []}
    mocker.patch.object(ss, "query_all_servers", mocker.AsyncMock(return_value=data))
    embed = await ss.ServerStatus(bot).get_global_status_embed(1, {"x": 1})
    assert len(embed.description) <= DISCORD_LIMIT
    if maps <= 13:
        assert all(f"**Mapa{i}**" in embed.description for i in range(maps))
        assert "Caido" in embed.description
    if players == 5:
        assert embed.description.count("Jugador numero 4") == maps


# --- Radares repetidos ---


async def test_new_radar_replaces_only_same_mode_and_channel(bot, mocker):
    rows = [
        (1, 10, 100, "radar"),
        (1, 10, 101, None),
        (1, 10, 102, "tribus"),
        (1, 11, 103, "radar"),
        (2, 10, 104, "radar"),
    ]
    rows += [(1, 10, 105, "radar"), (1, 10, 106, "radar"), (1, 10, 999, "radar")]
    await bot.db.executemany(
        "INSERT INTO k4ultra_messages (guild_id, channel_id, message_id, mode) VALUES (?, ?, ?, ?)", rows
    )
    errors = {105: _http_error(discord.NotFound, 404), 106: _http_error(discord.HTTPException, 500)}
    deleted = []

    def partial(mid):
        async def delete():
            deleted.append(mid)
            if mid in errors:
                raise errors[mid]

        return SimpleNamespace(delete=delete)

    channel = SimpleNamespace(id=10, get_partial_message=partial)
    await K4Ultra._remove_older_panels(SimpleNamespace(bot=bot), 1, channel, 999, "radar")

    assert sorted(deleted) == [100, 101, 105, 106]
    left = await bot.db.fetchall("SELECT message_id FROM k4ultra_messages ORDER BY 1")
    # 106 falló por un error de Discord: sigue registrado para no quedarse congelado.
    assert [r["message_id"] for r in left] == [102, 103, 104, 106, 999]


# --- Mutaciones y líneas ---


@pytest.fixture
def old_logs(tmp_path):
    folder = tmp_path / "1"
    folder.mkdir()
    (folder / "server_event.log").write_text(
        "2026-12-24 10:00:00 [INFO] MUTATION: Rex hp +2\n"
        '2026-12-24 10:00:01 [INFO] Claude: f"MUTATION: {self.dino} {stat_selected} +2")\n',
        encoding="utf-8",
    )
    (folder / "server_event.log.2026-12-23").write_text(
        "2026-12-23 10:00:00 [INFO] DOUBLE MUTATION: Dodo Alfa melee +4\n", encoding="utf-8"
    )
    (folder / "otro.txt").write_text("2026-12-22 10:00:00 MUTATION: No hp +2\n", encoding="utf-8")


async def _mutations(bot):
    rows = await bot.db.fetchall("SELECT dino, stat, amount FROM breeding_mutations ORDER BY created_at, id")
    return [tuple(r) for r in rows]


async def test_logged_mutations_are_imported_once(bot, old_logs):
    for _ in range(2):  # dos arranques
        await import_logged_mutations(bot)
        assert await _mutations(bot) == [("Dodo Alfa", "melee", 4), ("Rex", "hp", 2)]
    # Tras un /admin wipe no reaparecen al reiniciar.
    await bot.db.execute("DELETE FROM breeding_mutations")
    await import_logged_mutations(bot)
    assert await _mutations(bot) == []


async def test_failed_import_is_retried_and_does_not_block_the_cog(bot, old_logs, mocker):
    mocker.patch.object(breeding, "_read_logged_mutations", side_effect=OSError("disco"))
    cog = SimpleNamespace(bot=bot)
    await Breeding.cog_load(cog)
    assert await _mutations(bot) == []
    mocker.stopall()
    await Breeding.cog_load(cog)
    assert len(await _mutations(bot)) == 2


async def test_mutation_history_from_command_and_button(bot, old_logs, mock_interaction):
    mock_interaction.guild_id = 1
    await import_logged_mutations(bot)
    await bot.db.execute(
        "INSERT INTO breeding_mutations (guild_id, created_at, dino, stat) VALUES (2, '2026-12-24', 'Ajeno', 'hp')"
    )
    view = BreedingDashboardView(bot)
    for call in (
        lambda: Breeding.log_mutas.callback(SimpleNamespace(bot=bot), mock_interaction),
        lambda: view.ver_logs_mutas_btn.callback(mock_interaction),
    ):
        mock_interaction.response.send_message.reset_mock()
        await call()
        text = mock_interaction.response.send_message.call_args.kwargs["embed"].description
        assert "`2` mutaciones" in text
        assert text.index("**Rex** en **hp**") < text.index("**Doble muta** 🧬 **Dodo Alfa** en **melee**")
        assert "Ajeno" not in text


async def test_new_mutations_are_stored(bot, mock_interaction, mocker):
    """Las tres vías: botón del panel, +2 y +4 con /linea."""
    mock_interaction.guild_id = 1
    mocker.patch.object(Breeding, "log_mutation")
    cog = Breeding(bot)
    cog.check_alarms.cancel()
    mocker.patch.object(bot, "get_cog", return_value=cog)
    mocker.patch.object(breeding, "update_breeding_dashboards", mocker.AsyncMock())

    for value in (10, 12, 16, 17):  # alta, +2, +4 y un +1 que no es mutación
        await cog.upsert_stat("Rex", "hp", value, 1)
    view = StatSelectView(bot, "Rex")
    view.select = SimpleNamespace(values=["melee"])
    await view.select_callback(mock_interaction)

    assert await _mutations(bot) == [("Rex", "hp", 2), ("Rex", "hp", 4), ("Rex", "melee", 2)]
    assert [c.args[1] for c in Breeding.log_mutation.call_args_list][1] == "DOUBLE MUTATION: Rex hp +4"


def test_first_mutation_uses_the_common_server_log(mock_bot, tmp_path):
    """Si lo primero tras arrancar era una mutación, el registro iba a otro fichero."""
    guild_logger = logging.getLogger("ArkTribeBot.guild.778899")
    try:
        Breeding.log_mutation(SimpleNamespace(bot=mock_bot), 778899, "MUTATION: Rex hp +2")
        assert os.listdir(tmp_path / "778899") == ["server_event.log"]
    finally:
        for handler in list(guild_logger.handlers):
            handler.close()
            guild_logger.removeHandler(handler)


@pytest.mark.parametrize("page", [0, 1])
async def test_every_listed_dino_can_be_selected(bot, page):
    for i in range(DINOS_PER_PAGE + 3):
        await bot.db.execute("INSERT INTO dinos (guild_id, especie, hp) VALUES (1, ?, 10)", (f"Dino{i:02d}",))
    rows = await bot.db.fetchall("SELECT * FROM dinos ORDER BY especie")
    _, listed, _, total_pages = build_breeding_embed(rows, page)
    view = BreedingDashboardView(bot, rows, page)
    select = next(c for c in view.children if isinstance(c, discord.ui.Select))
    assert [o.value for o in select.options] == listed
    assert view.next_btn.disabled == (page == total_pages - 1)


# --- Puntos diarios ---


@pytest.mark.parametrize(
    "error, attempts",
    [
        (None, 1),
        (_http_error(discord.Forbidden, 403), 1),  # DMs cerrados: hasta mañana no se insiste
        (_http_error(discord.HTTPException, 500), 3),  # fallo pasajero: sí se reintenta
    ],
)
async def test_daily_points_attempts(bot, mocker, error, attempts):
    hour = datetime.now(ZoneInfo("Europe/Madrid")).hour
    await bot.db.execute(
        "INSERT INTO daily_points_users (guild_id, user_id, alert_hour, timezone) VALUES (1, 7, ?, 'es')",
        (hour,),
    )
    user = SimpleNamespace(send=mocker.AsyncMock(side_effect=error))
    mocker.patch.object(bot, "get_user", return_value=user)
    cog = DailyPoints(bot)
    cog.points_loop.cancel()
    for _ in range(3):
        await cog.points_loop.coro(cog)
    assert user.send.await_count == attempts
