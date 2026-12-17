"""Respuestas a las muertes en el canal de logs y su interruptor /admin muertes.

Con las respuestas desactivadas la muerte se sigue contando (tribe_kda y
tribe_death_log) pero el bot no contesta en el canal.
"""

import json

import discord
import pytest
from discord import app_commands

from cogs.admin import Admin
from cogs.log_processor import LogProcessor

GUILD_ID = 1000
LOG_CHANNEL_ID = 2000
DEATH_LINE = "Day 5, 10:30:00: Your Tribemember Alice - Lvl 100 was :knife: by a Rex - Lvl 50 (Rex)!"


def _message(mocker, content):
    msg = mocker.MagicMock(spec=discord.Message)
    msg.id = 555
    msg.content = content
    msg.embeds = []
    msg.attachments = []
    msg.webhook_id = None
    msg.guild = mocker.MagicMock()
    msg.guild.id = GUILD_ID
    msg.channel = mocker.MagicMock()
    msg.channel.id = LOG_CHANNEL_ID
    msg.author = mocker.MagicMock()
    msg.author.id = 777
    msg.author.bot = True
    sent = mocker.MagicMock()
    sent.add_reaction = mocker.AsyncMock()
    msg.reply = mocker.AsyncMock(return_value=sent)
    msg.add_reaction = mocker.AsyncMock()
    return msg


async def _setup_guild(bot, death_reactions):
    await bot.init_mock_db()
    if death_reactions is None:
        await bot.db.execute(
            "INSERT INTO guild_config (guild_id, log_channel_id) VALUES (?, ?)",
            (GUILD_ID, LOG_CHANNEL_ID),
        )
    else:
        await bot.db.execute(
            "INSERT INTO guild_config (guild_id, log_channel_id, death_reactions) VALUES (?, ?, ?)",
            (GUILD_ID, LOG_CHANNEL_ID, death_reactions),
        )
    await bot.db.execute(
        "INSERT INTO k4ultra_fixed_tribes (guild_id, name, members_json, is_own) VALUES (?, ?, ?, 1)",
        (GUILD_ID, "Propia", json.dumps(["Alice"])),
    )
    await bot.db.commit()


@pytest.fixture
def processor(mock_bot, mocker):
    mocker.patch.dict(LogProcessor.on_message.__globals__, {"get_guild_logger": mocker.MagicMock()})
    mocker.patch.object(mock_bot, "dispatch")
    return LogProcessor(mock_bot)


async def _deaths(bot):
    row = await bot.db.fetchone(
        "SELECT deaths FROM tribe_kda WHERE guild_id = ? AND player_name = ?", (GUILD_ID, "Alice")
    )
    return row["deaths"] if row else 0


@pytest.mark.parametrize("value", [1, None])  # None = fila anterior a la migración
async def test_death_reply_when_enabled(processor, mock_bot, mocker, value):
    await _setup_guild(mock_bot, value)
    msg = _message(mocker, DEATH_LINE)

    await processor.on_message(msg)

    assert await _deaths(mock_bot) == 1
    msg.reply.assert_awaited_once()


async def test_death_counted_without_reply_when_disabled(processor, mock_bot, mocker):
    await _setup_guild(mock_bot, 0)
    msg = _message(mocker, DEATH_LINE)

    await processor.on_message(msg)

    # Se cuenta igual (ranking / K/D/A) ...
    assert await _deaths(mock_bot) == 1
    log_rows = await mock_bot.db.fetchall("SELECT * FROM tribe_death_log WHERE guild_id = ?", (GUILD_ID,))
    assert len(log_rows) == 1
    # ... y los dashboards se refrescan, pero el bot no contesta.
    msg.reply.assert_not_awaited()
    mock_bot.dispatch.assert_called()


# --- /admin muertes -------------------------------------------------------------


@pytest.fixture
def admin_cog(mock_bot):
    return Admin(mock_bot)


async def _stored(bot, guild_id):
    row = await bot.db.fetchone("SELECT death_reactions FROM guild_config WHERE guild_id = ?", (guild_id,))
    return row["death_reactions"] if row else None


async def test_admin_muertes_toggles(admin_cog, mock_interaction, mock_bot, mocker):
    await mock_bot.init_mock_db()
    mock_interaction.client.is_authorized_admin = mocker.AsyncMock(return_value=True)
    guild_id = mock_interaction.guild_id

    off = app_commands.Choice(name="Desactivadas (Off)", value="off")
    await admin_cog.set_death_reactions.callback(admin_cog, mock_interaction, off)
    assert await _stored(mock_bot, guild_id) == 0

    on = app_commands.Choice(name="Activadas (On)", value="on")
    await admin_cog.set_death_reactions.callback(admin_cog, mock_interaction, on)
    assert await _stored(mock_bot, guild_id) == 1

    assert mock_interaction.response.send_message.await_count == 2
    assert mock_interaction.response.send_message.call_args.kwargs.get("ephemeral") is True


async def test_admin_muertes_denied_for_non_admin(admin_cog, mock_interaction, mock_bot, mocker):
    await mock_bot.init_mock_db()
    mock_interaction.client.is_authorized_admin = mocker.AsyncMock(return_value=False)

    off = app_commands.Choice(name="Desactivadas (Off)", value="off")
    await admin_cog.set_death_reactions.callback(admin_cog, mock_interaction, off)

    assert await _stored(mock_bot, mock_interaction.guild_id) is None
