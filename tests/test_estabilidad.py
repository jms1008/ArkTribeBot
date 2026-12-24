"""Regresiones de la revisión de estabilidad (diciembre 2026)."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import cogs.backup as backup
import cogs.server_status as ss
from cogs.k4ultra import relationships, sessions
from cogs.k4ultra.cog import K4Ultra
from cogs.warfare import AddBlacklistModal, PlayerDetailSelect
from db.schema import run_migrations

FMT = "%Y-%m-%d %H:%M:%S"


@pytest.fixture
async def bot(mock_bot, mocker):
    await mock_bot.init_mock_db()
    mocker.patch.object(mock_bot, "is_ready", return_value=True)
    mocker.patch.object(mock_bot, "get_guild", return_value=object())
    mocker.patch.object(mock_bot, "dispatch")
    await mock_bot.db.execute(
        "INSERT INTO guild_config (guild_id, update_interval, battlemetrics_urls) VALUES (1, 2, 'Fjo|1.1.1.1:1')"
    )
    await mock_bot.db.commit()
    return mock_bot


async def _rounds(bot, mocker, names, n=1, minutes_ago=2):
    """Ejecuta n rondas de K4Ultra, cada una ``minutes_ago`` después de la anterior."""
    mocker.patch.dict(sys.modules, {"cogs.server_status": ss})
    data = {"Fjo": {"players": [{"name": x, "duration": 10} for x in names], "error": None}}
    mocker.patch.object(ss, "query_all_servers", mocker.AsyncMock(return_value=data))
    for _ in range(n):
        last = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
        await bot.db.execute(
            "INSERT OR REPLACE INTO guild_loop_state VALUES (1, ?)", (last.isoformat(timespec="seconds"),)
        )
        await sessions.run(bot)


# --- K4Ultra: tiempo e identidades ---


async def test_playtime_counts_real_minutes(bot, mocker):
    await _rounds(bot, mocker, ["Pepe"], n=30)  # 30 rondas de 2 min
    row = await bot.db.fetchone("SELECT total_minutes FROM k4ultra_playtime")
    assert row["total_minutes"] == 60


@pytest.mark.parametrize("elapsed, expected", [(0, 1), (2, 2), (3, 3), (500, 4)])
def test_elapsed_minutes_is_capped(elapsed, expected):
    now = datetime.now(timezone.utc)
    assert sessions._elapsed_minutes(now, now - timedelta(minutes=elapsed), 2) == expected


async def test_last_run_without_timezone_does_not_stop_the_loop(bot, mocker):
    await _rounds(bot, mocker, ["Pepe"], n=0)
    await bot.db.execute("INSERT INTO guild_loop_state VALUES (1, '2026-06-22T20:11:59')")
    await sessions.run(bot)
    assert await bot.db.fetchone("SELECT 1 FROM k4ultra_sessions")


async def test_real_name_with_number_keeps_one_session(bot, mocker):
    await _rounds(bot, mocker, ["Colin_194", "123", "123"], n=5)
    rows = await bot.db.fetchall("SELECT player_name, COUNT(*) AS n FROM k4ultra_sessions GROUP BY 1")
    assert {r["player_name"]: r["n"] for r in rows} == {"Colin_194": 1, "123": 1, "123_1": 1}


# --- Relaciones ---


async def _add_yesterday_sessions(bot, players):
    start = (datetime.now() - timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    for p in players:
        await bot.db.execute(
            "INSERT INTO k4ultra_sessions (guild_id, player_name, map_name, start_time, end_time, is_active) "
            "VALUES (1, ?, 'Fjo', ?, ?, 0)",
            (p, start.strftime(FMT), (start + timedelta(hours=3)).strftime(FMT)),
        )


async def test_relationship_points_added_once(bot):
    await _add_yesterday_sessions(bot, "ABCDEFGH")
    await relationships.run(bot)
    rows = await bot.db.fetchall("SELECT probability_score, shared_minutes FROM k4ultra_relationships")
    assert len(rows) == 28
    assert {tuple(r) for r in rows} == {(3, 180)}  # 1 por solapamiento + 2 por sincronía


async def test_restarts_do_not_repeat_decay(bot):
    await bot.db.execute(
        "INSERT INTO k4ultra_relationships (guild_id, player1, player2, probability_score) VALUES (1,'X','Y',100)"
    )
    for _ in range(4):
        await relationships.run(bot)
    row = await bot.db.fetchone("SELECT probability_score FROM k4ultra_relationships")
    assert row["probability_score"] == 95


async def test_relationship_loop_starts_with_the_cog(bot, mocker):
    """Solo arrancaba desde /inicio_ark: en producción llevaba parado un mes."""
    gather = mocker.patch.object(K4Ultra.gather_player_data, "start")
    calc = mocker.patch.object(K4Ultra.calculate_relationships, "start")
    mocker.patch("discord.ext.tasks.Loop.start")
    cog = K4Ultra(bot)
    assert cog.calculate_relationships.start.called or calc.called
    assert cog.gather_player_data.start.called or gather.called


async def test_merge_combines_shared_relationships(bot, mock_interaction, mocker):
    db = bot.db
    for p1, p2, score, manual in [
        ("Ana", "Bea", 9, 0),
        ("Ana", "Zoe", 5, 0),
        ("Bea", "Zoe", 7, 0),
        ("Ana", "Leo", 100, 1),
    ]:
        await db.execute(
            "INSERT INTO k4ultra_relationships (guild_id, player1, player2, probability_score, is_manual, shared_minutes) "
            "VALUES (1, ?, ?, ?, ?, 10)",
            (p1, p2, score, manual),
        )
    mock_interaction.guild_id = 1
    mock_interaction.client.is_authorized_admin = mocker.AsyncMock(return_value=True)
    await K4Ultra.tribu_fusionar.callback(mocker.MagicMock(bot=bot), mock_interaction, "Ana", "Bea")

    rows = await db.fetchall(
        "SELECT player1, player2, probability_score, is_manual, shared_minutes FROM k4ultra_relationships ORDER BY 2"
    )
    assert [tuple(r) for r in rows] == [("Bea", "Leo", 100, 1, 10), ("Bea", "Zoe", 12, 0, 20)]


async def test_weekly_snapshot_keeps_ranking_and_ignores_last_year(bot, mocker):
    class Monday(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 21, 9)

    mocker.patch.object(relationships, "datetime", Monday)
    await bot.db.execute(
        "INSERT INTO k4ultra_playtime (guild_id, player_name, map_name, total_minutes) VALUES (1,'Pepe','Fjo',600)"
    )
    await bot.db.execute(
        "INSERT INTO k4ultra_snapshots (guild_id, week_number, embed_json, created_at) VALUES (1, 52, '{}', '2020-01-01')"
    )
    await relationships.run(bot)
    await relationships.run(bot)
    rows = await bot.db.fetchall("SELECT embed_json FROM k4ultra_snapshots ORDER BY created_at DESC")
    assert len(rows) == 2
    assert "Pepe" in json.loads(rows[0]["embed_json"])["description"]


# --- Blacklist ---


async def test_auto_blacklist_gets_unique_number(bot, mocker):
    await bot.db.execute("INSERT INTO blacklist (guild_id, player, entry_number) VALUES (1, 'E', 7)")
    await bot.db.execute(
        "INSERT INTO k4ultra_fixed_tribes (guild_id, name, members_json, is_own) VALUES (1, 'N', '[\"yo\"]', 1)"
    )
    await _rounds(bot, mocker, ["Uno", "Dos"])
    rows = await bot.db.fetchall("SELECT entry_number FROM blacklist ORDER BY id")
    assert [r["entry_number"] for r in rows] == [7, 8, 9]


async def test_migration_repairs_numbers_and_is_idempotent(bot):
    for guild, player, num in [
        (1, "a", 2),
        (1, "b", 3),
        (1, "c", 3),
        (1, "d", None),
        (2, "z", 3),
        (2, "y", None),
    ]:
        await bot.db.execute(
            "INSERT INTO blacklist (guild_id, player, entry_number) VALUES (?, ?, ?)", (guild, player, num)
        )
    for _ in range(2):
        await run_migrations(bot.db.conn)
        rows = await bot.db.fetchall("SELECT player, entry_number FROM blacklist ORDER BY id")
        assert [tuple(r) for r in rows] == [("a", 2), ("b", 3), ("c", 4), ("d", 5), ("z", 3), ("y", 4)]


async def test_adding_known_player_marks_enemy_without_duplicating(bot, mock_interaction):
    await bot.db.execute(
        "INSERT INTO blacklist (guild_id, player, tribe, map, notes, is_enemy, entry_number) "
        "VALUES (1, 'Malo', 'Desconocido', 'Fjo', 'nota', 0, 1)"
    )
    mock_interaction.guild_id = 1
    modal = AddBlacklistModal(bot)
    modal.player._value, modal.tribe._value = "Malo", "Shadow"
    await modal.on_submit(mock_interaction)
    rows = await bot.db.fetchall("SELECT tribe, map, notes, is_enemy, entry_number FROM blacklist")
    assert [tuple(r) for r in rows] == [("Shadow", "Fjo", "nota", 1, 1)]


async def test_player_select_has_no_repeated_values(bot):
    rows = [{"player": "123_5", "tribe": "a"}, {"player": "123_5", "tribe": "b"}]
    assert len(PlayerDetailSelect(bot, rows).options) == 1


# --- Esquema, backup y arranque ---


async def test_legacy_event_options_gets_guild_id(bot):
    await bot.db.execute("DROP TABLE event_options")
    await bot.db.execute(
        "CREATE TABLE event_options (id INTEGER PRIMARY KEY, event_id INTEGER, option_text TEXT)"
    )
    await run_migrations(bot.db.conn)
    await bot.db.execute("INSERT INTO event_options (guild_id, event_id) VALUES (1, 1)")


async def test_backup_includes_wal_changes(bot, tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "BACKUP_DIR", str(tmp_path / "backups"))
    await bot.db.execute("INSERT INTO todos (guild_id, tarea) VALUES (1, 'reciente')")
    await bot.db.commit()
    for _ in range(2):  # el segundo sobrescribe el del mismo día
        target = backup._do_backup(bot.db_name)
    with closing(sqlite3.connect(target)) as copy:
        assert copy.execute("SELECT tarea FROM todos").fetchall() == [("reciente",)]
        assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert os.listdir(tmp_path / "backups") == [os.path.basename(target)]


def test_main_is_not_loaded_twice(tmp_path):
    """``python main.py`` + ``from main import ...`` ejecutaba main.py dos veces."""
    root = Path(__file__).resolve().parent.parent
    code = f"""
import logging, logging.handlers, runpy, sys
# Sin ficheros de log reales; sin token, main.py termina antes de conectar.
logging.handlers.TimedRotatingFileHandler = lambda *a, **k: logging.NullHandler()
sys.path.insert(0, {str(root)!r})
runpy.run_path({str(root / "main.py")!r}, run_name="__main__")
import cogs.log_processor
"""
    env = {**os.environ, "DISCORD_TOKEN": "", "PYTHONUTF8": "1"}
    res = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8", env=env, cwd=tmp_path
    )
    assert res.returncode == 0, res.stderr
    assert res.stderr.count("NUEVA SESIÓN") == 1
