"""Tests del ruido de consultas: sin BattleMetrics, espera para servidores caídos,
guilds de los que el bot ya salió y ediciones de dashboards K4Ultra sin cambios."""

import sys
from types import SimpleNamespace

import discord
import pytest

from cogs import server_status as ss
from cogs.k4ultra import sessions
from cogs.server_status import ServerStatus
from utils.guilds import bot_left_guild

ADDR = ("1.2.3.4", 7777)
SERVERS = {"Fjo": ADDR}


def _patch_query_all_servers(mocker, **kwargs):
    """sessions.run importa query_all_servers en cada llamada desde sys.modules, y
    test_cog_loading puede haber recargado o descargado los cogs: se fija ``ss`` como
    el módulo de sys.modules durante el test y se parchea ahí."""
    mocker.patch.dict(sys.modules, {"cogs.server_status": ss})
    return mocker.patch.object(ss, "query_all_servers", mocker.AsyncMock(**kwargs))


def _info(players=0):
    return SimpleNamespace(map_name="Fjordur", player_count=players, max_players=70, ping=0.05)


@pytest.fixture
def fetch(mocker):
    """A2S simulado: por defecto falla con timeout. ``fetch.side_effect`` lo cambia."""
    return mocker.patch.object(ss, "_fetch_single_server", side_effect=TimeoutError())


@pytest.fixture
def clock(mocker):
    """Reloj controlable para la espera de 30 min."""
    now = {"t": 1_000_000.0}
    mocker.patch.object(ss._time, "time", side_effect=lambda: now["t"])
    return now


async def _round(bot, clock, guild_id=1):
    """Una ronda del loop: la caché A2S ya caducó."""
    clock["t"] += ss._A2S_CACHE_TTL + 1
    return await ss.query_all_servers(bot, guild_id, SERVERS)


# --- 1. Sin BattleMetrics --------------------------------------------------------


def test_battlemetrics_fallback_removed():
    assert not hasattr(ss, "_fetch_from_battlemetrics")
    assert not hasattr(ss, "MockA2SInfo")
    assert not hasattr(ss, "aiohttp")


async def test_a2s_failure_is_reported_without_fallback(mocker, mock_bot, clock):
    info = mocker.patch.object(ss.a2s, "info", side_effect=OSError("timed out"))

    result = await ss.query_all_servers(mock_bot, 1, SERVERS)

    assert info.call_count == 1
    assert result["Fjo"]["error"] == "timed out"


# --- 2. Espera para servidores caídos ----------------------------------------------


async def test_single_failure_does_not_trigger_backoff(mock_bot, fetch, clock):
    await _round(mock_bot, clock)
    fetch.side_effect = None
    fetch.return_value = (_info(1), [SimpleNamespace(name="Ana", duration=60.0)])

    result = await _round(mock_bot, clock)

    assert fetch.call_count == 2
    assert result["Fjo"]["error"] is None
    assert ADDR not in ss._down_servers


async def _fail_until_backoff(mock_bot, clock):
    for _ in range(ss.FAILS_BEFORE_BACKOFF):
        await _round(mock_bot, clock)


async def test_repeated_failures_wait_and_stay_down(mock_bot, fetch, clock):
    await _fail_until_backoff(mock_bot, clock)
    assert fetch.call_count == ss.FAILS_BEFORE_BACKOFF

    # Las esperas crecen y se quedan en la última. Durante cada una no se consulta,
    # pero el servidor sigue saliendo como caído.
    calls = ss.FAILS_BEFORE_BACKOFF
    for step in (*ss.BACKOFF_STEPS_S, ss.BACKOFF_STEPS_S[-1]):
        state = ss._down_servers[ADDR]
        assert state["next_try"] - clock["t"] <= step
        ss._a2s_cache.clear()
        clock["t"] = state["next_try"] - 1
        result = await ss.query_all_servers(mock_bot, 1, SERVERS)
        assert result["Fjo"]["error"] == "TimeoutError"
        assert fetch.call_count == calls

        ss._a2s_cache.clear()
        clock["t"] = state["next_try"]
        await ss.query_all_servers(mock_bot, 1, SERVERS)
        calls += 1
        assert fetch.call_count == calls
        assert ss._down_servers[ADDR]["next_try"] > clock["t"]


async def test_daily_restart_recovers_quickly(mock_bot, fetch, clock):
    """Regresión real (24-12-2026): un reinicio de ~6 min dejaba el bot ciego 32-48 min."""
    start = clock["t"]
    ok = (_info(), [])

    def answer(*_a, **_k):
        if clock["t"] - start < 6 * 60:
            raise TimeoutError
        return ok

    fetch.side_effect = answer
    seen_at = None
    for _ in range(60):
        ss._a2s_cache.clear()
        if (await ss.query_all_servers(mock_bot, 1, SERVERS))["Fjo"]["error"] is None:
            seen_at = clock["t"] - start
            break
        clock["t"] += 60
    assert seen_at is not None and seen_at <= 12 * 60


async def test_server_back_up_returns_to_normal_rhythm(mock_bot, fetch, clock):
    await _fail_until_backoff(mock_bot, clock)
    clock["t"] += ss.BACKOFF_STEPS_S[0]
    fetch.side_effect = None
    fetch.return_value = (_info(), [])

    result = await _round(mock_bot, clock)
    assert result["Fjo"]["error"] is None
    assert ADDR not in ss._down_servers

    # Vuelve a consultarse en cada ronda.
    calls = fetch.call_count
    await _round(mock_bot, clock)
    await _round(mock_bot, clock)
    assert fetch.call_count == calls + 2


async def test_manual_status_queries_even_in_backoff(mock_bot, fetch, clock):
    for _ in range(ss.FAILS_BEFORE_BACKOFF):
        await _round(mock_bot, clock)
    cog = ServerStatus(mock_bot)
    calls = fetch.call_count

    # El refresco automático (status_loop) respeta la espera...
    embed = await cog.get_server_embed("Fjo", SERVERS, 1)
    assert fetch.call_count == calls
    assert "Error" in embed.title
    assert "TimeoutError" in embed.description

    # ...pero /status pedido a mano consulta de verdad.
    fetch.side_effect = None
    fetch.return_value = (_info(), [])
    embed = await cog.get_server_embed("Fjo", SERVERS, 1, manual=True)
    assert fetch.call_count == calls + 1
    assert "Estado" in embed.title
    assert ADDR not in ss._down_servers


# --- 3. Guilds de los que el bot ya salió -------------------------------------------


def _bot(ready=True, guilds=()):
    present = {g: object() for g in guilds}
    return SimpleNamespace(is_ready=lambda: ready, get_guild=present.get)


def test_bot_left_guild():
    assert bot_left_guild(_bot(guilds=[1]), 2) is True
    assert bot_left_guild(_bot(guilds=[1]), 1) is False
    # Aún conectando: la caché de guilds no está completa.
    assert bot_left_guild(_bot(ready=False), 2) is False


def test_unavailable_guild_is_not_left():
    """Un guild no disponible sigue en la caché de discord.py (unavailable=True)."""
    unavailable = SimpleNamespace(id=1, unavailable=True)
    bot = SimpleNamespace(is_ready=lambda: True, get_guild={1: unavailable}.get)
    assert bot_left_guild(bot, 1) is False


@pytest.fixture
async def db_bot(mock_bot):
    await mock_bot.init_mock_db()
    for gid in (1, 2):
        await mock_bot.db.execute(
            "INSERT INTO guild_config (guild_id, battlemetrics_urls, update_interval) VALUES (?, ?, 1)",
            (gid, f"Fjo|1.2.3.{gid}:7777"),
        )
    await mock_bot.db.commit()
    return mock_bot


def _only_in_guild(mocker, bot, guild_id):
    mocker.patch.object(bot, "is_ready", return_value=True)
    mocker.patch.object(bot, "get_guild", side_effect=lambda g: object() if g == guild_id else None)


def _channel(mocker, bot):
    message = mocker.MagicMock()
    message.edit = mocker.AsyncMock()
    channel = mocker.MagicMock()
    channel.fetch_message = mocker.AsyncMock(return_value=message)
    mocker.patch.object(bot, "get_channel", return_value=channel)
    return channel, message


async def test_status_loop_skips_left_guild(mocker, db_bot):
    for gid in (1, 2):
        await db_bot.db.execute(
            "INSERT INTO status_messages (guild_id, channel_id, message_id, map_name) VALUES (?, ?, ?, 'Fjo')",
            (gid, 10 + gid, 100 + gid),
        )
    await db_bot.db.commit()
    _only_in_guild(mocker, db_bot, 1)
    mocker.patch.object(db_bot, "wait_until_ready", mocker.AsyncMock())
    channel, _message = _channel(mocker, db_bot)
    cog = ServerStatus(db_bot)
    mocker.patch.object(cog, "get_server_embed", mocker.AsyncMock(return_value=discord.Embed()))

    await cog.status_loop.coro(cog)

    assert [c.args[2] for c in cog.get_server_embed.call_args_list] == [1]
    # El registro del guild 2 no se borra.
    rows = await db_bot.db.fetchall("SELECT guild_id FROM status_messages ORDER BY guild_id")
    assert [r["guild_id"] for r in rows] == [1, 2]


async def test_global_status_loop_skips_left_guild(mocker, db_bot):
    for gid in (1, 2):
        await db_bot.db.execute(
            "INSERT INTO status_online_messages (guild_id, channel_id, message_id) VALUES (?, ?, ?)",
            (gid, 10 + gid, 100 + gid),
        )
    await db_bot.db.commit()
    _only_in_guild(mocker, db_bot, 1)
    mocker.patch.object(db_bot, "wait_until_ready", mocker.AsyncMock())
    _channel(mocker, db_bot)
    cog = ServerStatus(db_bot)
    mocker.patch.object(cog, "get_global_status_embed", mocker.AsyncMock(return_value=discord.Embed()))

    await cog.global_status_loop.coro(cog)

    assert [c.args[0] for c in cog.get_global_status_embed.call_args_list] == [1]
    rows = await db_bot.db.fetchall("SELECT guild_id FROM status_online_messages")
    assert len(rows) == 2


async def test_k4ultra_run_skips_left_guild(mocker, db_bot):
    _only_in_guild(mocker, db_bot, 1)
    query = _patch_query_all_servers(mocker, return_value={})

    await sessions.run(db_bot)

    assert [c.args[1] for c in query.call_args_list] == [1]


# --- 4. Dashboards K4Ultra: editar solo si cambia el contenido ---------------------


@pytest.fixture
async def k4_bot(mocker, db_bot):
    await db_bot.db.execute(
        "INSERT INTO k4ultra_messages (guild_id, channel_id, message_id, mode) VALUES (1, 11, 501, 'radar')"
    )
    await db_bot.db.commit()
    _only_in_guild(mocker, db_bot, 1)
    _patch_query_all_servers(mocker, return_value={})
    sessions._dashboard_signatures.clear()
    yield db_bot
    sessions._dashboard_signatures.clear()


def _pages(text):
    embed = discord.Embed(title="Radar", description=text)
    embed.set_footer(text="Página 1/1")
    return [embed], ["Ana"], {}


async def test_k4ultra_dashboard_edited_only_when_content_changes(mocker, k4_bot):
    _channel_mock, message = _channel(mocker, k4_bot)
    gen = mocker.patch.object(sessions, "generate_k4ultra_embed", mocker.AsyncMock(return_value=_pages("A")))

    await sessions.run(k4_bot)
    assert message.edit.await_count == 1  # primera ronda: siempre edita

    await k4_bot.db.execute("UPDATE guild_loop_state SET last_a2s_run = NULL")
    await sessions.run(k4_bot)
    assert message.edit.await_count == 1  # mismo contenido: no edita

    gen.return_value = _pages("B")
    await k4_bot.db.execute("UPDATE guild_loop_state SET last_a2s_run = NULL")
    await sessions.run(k4_bot)
    assert message.edit.await_count == 2  # contenido nuevo: edita


async def test_k4ultra_select_options_change_triggers_edit(mocker, k4_bot):
    _channel_mock, message = _channel(mocker, k4_bot)
    gen = mocker.patch.object(sessions, "generate_k4ultra_embed", mocker.AsyncMock(return_value=_pages("A")))
    await sessions.run(k4_bot)

    embeds, _players, _aliases = _pages("A")
    gen.return_value = (embeds, ["Ana"], {"Ana": "Main"})
    await k4_bot.db.execute("UPDATE guild_loop_state SET last_a2s_run = NULL")
    await sessions.run(k4_bot)

    assert message.edit.await_count == 2


async def test_k4ultra_after_restart_edits_again_to_rebind_view(mocker, k4_bot):
    """Tras reiniciar (firmas en memoria vacías) se edita aunque el contenido sea
    el mismo, para enlazar de nuevo el mensaje con su K4UltraView."""
    _channel_mock, message = _channel(mocker, k4_bot)
    mocker.patch.object(sessions, "generate_k4ultra_embed", mocker.AsyncMock(return_value=_pages("A")))
    await sessions.run(k4_bot)

    sessions._dashboard_signatures.clear()  # reinicio del proceso
    await k4_bot.db.execute("UPDATE guild_loop_state SET last_a2s_run = NULL")
    await sessions.run(k4_bot)

    assert message.edit.await_count == 2
    view = message.edit.call_args.kwargs["view"]
    assert view.guild_id == 1
    assert view.mode == "radar"


async def test_k4ultra_failed_edit_is_retried(mocker, k4_bot):
    _channel_mock, message = _channel(mocker, k4_bot)
    message.edit.side_effect = [discord.HTTPException(mocker.MagicMock(status=429), "rate limited"), None]
    mocker.patch.object(sessions, "generate_k4ultra_embed", mocker.AsyncMock(return_value=_pages("A")))

    await sessions.run(k4_bot)
    await k4_bot.db.execute("UPDATE guild_loop_state SET last_a2s_run = NULL")
    await sessions.run(k4_bot)

    assert message.edit.await_count == 2
