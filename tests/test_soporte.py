"""Tests de los mensajes de soporte del canal de logs (para el panel web).

Un mensaje de una persona que empieza por "." se guarda en ``soporte_mensajes``,
recibe la reacción 📨 y no pasa al procesado de logs del juego.
"""

from datetime import datetime, timezone

import discord
import pytest

from cogs.log_processor import LogProcessor
from utils.parsing import extract_soporte_text, is_soporte_image

GUILD_ID = 1000
LOG_CHANNEL_ID = 2000
UPLOAD_CHANNEL_ID = 3000
CREATED_AT = datetime(2026, 12, 11, 18, 30, tzinfo=timezone.utc)


def _patch_lp(mocker, name, **kwargs):
    """Parchea un nombre en el módulo donde vive LogProcessor.

    Otros tests (carga de cogs) pueden re-importar ``cogs.log_processor``; parchear
    por ruta tocaría el módulo nuevo y no el que usa la clase importada aquí.
    """
    mock = mocker.MagicMock(**kwargs)
    mocker.patch.dict(LogProcessor.on_message.__globals__, {name: mock})
    return mock


# --- Detección del "." ------------------------------------------------------


@pytest.mark.parametrize(
    "content, expected",
    [
        (".hola, el bot no avisa", "hola, el bot no avisa"),
        ("   .  con espacios  ", "con espacios"),
        (".", ""),
        (".log de policia", "log de policia"),
        ("..", None),
        ("...", None),
        ("... qué raro", None),
        (".5", None),
        (".5 metros", None),
        ("hola.", None),
        ("", None),
        (None, None),
    ],
)
def test_extract_soporte_text(content, expected):
    assert extract_soporte_text(content) == expected


@pytest.mark.parametrize(
    "content_type, size, expected",
    [
        ("image/png", 1000, True),
        ("image/jpeg", 1000, True),
        ("image/webp", 1000, True),
        ("image/gif", 1000, True),
        ("IMAGE/PNG", 1000, True),
        ("image/png", 10 * 1024 * 1024, True),
        ("image/png", 10 * 1024 * 1024 + 1, False),
        ("image/bmp", 1000, False),
        ("video/mp4", 1000, False),
        ("text/plain; charset=utf-8", 1000, False),
        (None, 1000, False),
    ],
)
def test_is_soporte_image(content_type, size, expected):
    assert is_soporte_image(content_type, size) is expected


# --- Integración con LogProcessor ---------------------------------------------


def _attachment(mocker, content_type="image/png", size=1000):
    att = mocker.MagicMock(spec=discord.Attachment)
    att.content_type = content_type
    att.size = size
    att.to_file = mocker.AsyncMock(return_value=mocker.MagicMock(spec=discord.File))
    return att


def _message(mocker, content, attachments=(), *, bot=False, webhook_id=None, msg_id=555):
    msg = mocker.MagicMock(spec=discord.Message)
    msg.id = msg_id
    msg.content = content
    msg.embeds = []
    msg.attachments = list(attachments)
    msg.webhook_id = webhook_id
    msg.created_at = CREATED_AT
    msg.guild = mocker.MagicMock()
    msg.guild.id = GUILD_ID
    msg.channel = mocker.MagicMock()
    msg.channel.id = LOG_CHANNEL_ID
    msg.author = mocker.MagicMock()
    msg.author.id = 777
    msg.author.bot = bot
    msg.author.display_name = "Jonás"
    msg.author.display_avatar.url = "https://cdn.example/avatar.png"
    msg.add_reaction = mocker.AsyncMock()
    return msg


@pytest.fixture
async def processor(mock_bot, mocker):
    await mock_bot.init_mock_db()
    await mock_bot.db.execute(
        "INSERT INTO guild_config (guild_id, log_channel_id, upload_channel_id) VALUES (?, ?, ?)",
        (GUILD_ID, LOG_CHANNEL_ID, UPLOAD_CHANNEL_ID),
    )
    await mock_bot.db.commit()
    _patch_lp(mocker, "get_guild_logger")
    return LogProcessor(mock_bot)


@pytest.fixture
def upload_channel(mock_bot, mocker):
    canal = mocker.MagicMock()
    canal.send = mocker.AsyncMock(return_value=mocker.MagicMock(id=9999))
    mocker.patch.object(mock_bot, "get_channel", return_value=canal)
    return canal


async def _rows(bot):
    return await bot.db.fetchall("SELECT * FROM soporte_mensajes ORDER BY id")


async def test_guarda_mensaje_sin_imagenes(processor, mock_bot, mocker, upload_channel):
    tripwire = _patch_lp(mocker, "contains_tripwire", return_value=False)
    msg = _message(mocker, ".el panel de policia no va")

    await processor.on_message(msg)

    rows = await _rows(mock_bot)
    assert len(rows) == 1
    row = rows[0]
    assert row["guild_id"] == GUILD_ID
    assert row["canal_id"] == LOG_CHANNEL_ID
    assert row["mensaje_id"] == 555
    assert row["autor_id"] == 777
    assert row["autor_nombre"] == "Jonás"
    assert row["autor_avatar"] == "https://cdn.example/avatar.png"
    assert row["texto"] == "el panel de policia no va"
    assert row["n_imagenes"] == 0
    assert row["copia_mensaje_id"] is None
    assert row["creado_en"] == int(CREATED_AT.timestamp())
    msg.add_reaction.assert_awaited_once_with("📨")
    upload_channel.send.assert_not_called()
    # No pasa al procesado de logs (no dispara tripwires).
    tripwire.assert_not_called()


async def test_guarda_imagenes_y_copia_en_un_mensaje(processor, mock_bot, mocker, upload_channel):
    atts = [_attachment(mocker) for _ in range(5)]
    atts.insert(1, _attachment(mocker, content_type="video/mp4"))
    atts.insert(2, _attachment(mocker, size=11 * 1024 * 1024))
    msg = _message(mocker, ".mira esto", atts)

    await processor.on_message(msg)

    upload_channel.send.assert_awaited_once()
    files = upload_channel.send.call_args.kwargs["files"]
    assert len(files) == 4  # máximo 4 imágenes válidas
    row = (await _rows(mock_bot))[0]
    assert row["n_imagenes"] == 4
    assert row["copia_mensaje_id"] == 9999


async def test_solo_imagen_sin_texto(processor, mock_bot, mocker, upload_channel):
    msg = _message(mocker, ".", [_attachment(mocker)])

    await processor.on_message(msg)

    row = (await _rows(mock_bot))[0]
    assert row["texto"] == ""
    assert row["n_imagenes"] == 1


async def test_sin_canal_de_copias(processor, mock_bot, mocker):
    await mock_bot.db.execute(
        "UPDATE guild_config SET upload_channel_id = NULL WHERE guild_id = ?", (GUILD_ID,)
    )
    await mock_bot.db.commit()
    msg = _message(mocker, ".foto", [_attachment(mocker)])

    await processor.on_message(msg)

    row = (await _rows(mock_bot))[0]
    assert row["n_imagenes"] == 1
    assert row["copia_mensaje_id"] is None
    msg.add_reaction.assert_awaited_once_with("📨")


async def test_falla_la_copia(processor, mock_bot, mocker, upload_channel):
    upload_channel.send.side_effect = discord.HTTPException(mocker.MagicMock(status=500), "boom")
    msg = _message(mocker, ".foto", [_attachment(mocker)])

    await processor.on_message(msg)

    row = (await _rows(mock_bot))[0]
    assert row["n_imagenes"] == 1
    assert row["copia_mensaje_id"] is None


async def test_punto_solo_sin_imagenes_se_ignora(processor, mock_bot, mocker):
    tripwire = _patch_lp(mocker, "contains_tripwire", return_value=False)
    msg = _message(mocker, ".", [_attachment(mocker, content_type="video/mp4")])

    await processor.on_message(msg)

    assert await _rows(mock_bot) == []
    msg.add_reaction.assert_not_called()
    tripwire.assert_not_called()


@pytest.mark.parametrize(
    "content, kwargs",
    [
        ("... vaya raid", {}),
        (".5 de daño", {}),
        ("hola", {}),
        (".soporte", {"bot": True}),
        (".soporte", {"webhook_id": 42}),
    ],
)
async def test_no_es_soporte_pasa_al_procesado(processor, mock_bot, mocker, content, kwargs):
    tripwire = _patch_lp(mocker, "contains_tripwire", return_value=False)
    msg = _message(mocker, content, **kwargs)

    await processor.on_message(msg)

    assert await _rows(mock_bot) == []
    msg.add_reaction.assert_not_called()
    tripwire.assert_called_once()


async def test_fuera_del_canal_de_logs_no_se_guarda(processor, mock_bot, mocker):
    msg = _message(mocker, ".hola")
    msg.channel.id = 1234

    await processor.on_message(msg)

    assert await _rows(mock_bot) == []


async def test_mismo_mensaje_no_se_duplica(processor, mock_bot, mocker):
    msg = _message(mocker, ".hola")

    await processor.on_message(msg)
    await processor.on_message(msg)

    assert len(await _rows(mock_bot)) == 1
