import pytest
from discord import app_commands

from cogs.admin import WIPE_TABLES, Admin
from utils import i18n


@pytest.fixture
async def admin_cog(mock_bot):
    return Admin(mock_bot)


@pytest.mark.asyncio
async def test_wipe_db_command(admin_cog, mock_interaction, mock_bot, mocker):
    """Verifica que /admin wipe borra realmente TODAS las tablas de datos del guild,
    incluidas las que históricamente sobrevivían (K4Ultra, perfiles, KDA, alarmas)."""
    await mock_bot.init_mock_db()
    guild_id = mock_interaction.guild_id

    # Insertamos datos en varias tablas para luego verificar el borrado.
    await mock_bot.db.execute("INSERT INTO blacklist (guild_id, player) VALUES (?, ?)", (guild_id, "Enemy"))
    await mock_bot.db.execute(
        "INSERT INTO blacklist (guild_id, player) VALUES (?, ?)", (guild_id + 1, "Otro")
    )
    await mock_bot.db.execute("INSERT INTO scouts (guild_id, tribu_enemiga) VALUES (?, ?)", (guild_id, "X"))
    # Tablas que el wipe antiguo NO borraba (regresión del contrato "borra TODO").
    await mock_bot.db.execute(
        "INSERT INTO k4ultra_playtime (guild_id, player_name, map_name, total_minutes, last_seen) "
        "VALUES (?, 'bob', 'Fjordur', 100, '2026-01-01 00:00:00')",
        (guild_id,),
    )
    await mock_bot.db.execute(
        "INSERT INTO tribe_characters (guild_id, character_name, player_name) VALUES (?, 'Char', 'Bob')",
        (guild_id,),
    )
    await mock_bot.db.execute(
        "INSERT INTO tribe_kda (guild_id, player_name, deaths) VALUES (?, 'Bob', 5)", (guild_id,)
    )
    await mock_bot.db.execute(
        "INSERT INTO map_alarms (guild_id, user_id, map_name, channel_id) VALUES (?, 1, 'Fjordur', 2)",
        (guild_id,),
    )
    await mock_bot.db.execute(
        "INSERT INTO kda_messages (guild_id, channel_id, message_id) VALUES (?, 1, 2)", (guild_id,)
    )
    await mock_bot.db.commit()

    mock_interaction.client.is_authorized_admin = mocker.AsyncMock(return_value=True)

    await admin_cog.wipe_db.callback(admin_cog, mock_interaction)

    # El comando solo pide confirmación: todavía no se ha borrado nada.
    assert await mock_bot.db.fetchall("SELECT 1 FROM blacklist WHERE guild_id = ?", (guild_id,))
    view = mock_interaction.response.send_message.call_args.kwargs["view"]
    await view.confirm_btn.callback(mock_interaction)

    # TODO el guild interactuado debe quedar vacío.
    for table in (
        "blacklist",
        "scouts",
        "k4ultra_playtime",
        "tribe_characters",
        "tribe_kda",
        "map_alarms",
        "kda_messages",
    ):
        rows = await mock_bot.db.fetchall(f"SELECT 1 FROM {table} WHERE guild_id = ?", (guild_id,))  # noqa: S608
        assert rows == [], f"La tabla {table} no se vació en el wipe"

    # Los datos de OTRO guild deben seguir intactos.
    other_bl = await mock_bot.db.fetchall("SELECT player FROM blacklist WHERE guild_id = ?", (guild_id + 1,))
    assert len(other_bl) == 1


@pytest.mark.asyncio
async def test_clear_updates_forgets_all_dashboards(admin_cog, mock_interaction, mock_bot, mocker):
    """Regresión: /admin clear olvidaba kda_messages y k4ultra_messages, dejando
    al ranking y al radar editando mensajes viejos."""
    await mock_bot.init_mock_db()
    guild_id = mock_interaction.guild_id

    for table in ("todo_messages", "kda_messages", "k4ultra_messages"):
        await mock_bot.db.execute(
            f"INSERT INTO {table} (guild_id, channel_id, message_id) VALUES (?, 1, 2)",  # noqa: S608
            (guild_id,),
        )
    await mock_bot.db.commit()

    mock_interaction.client.is_authorized_admin = mocker.AsyncMock(return_value=True)
    await admin_cog.clear_updates.callback(admin_cog, mock_interaction)

    for table in ("todo_messages", "kda_messages", "k4ultra_messages"):
        rows = await mock_bot.db.fetchall(f"SELECT 1 FROM {table} WHERE guild_id = ?", (guild_id,))  # noqa: S608
        assert rows == [], f"{table} no se limpió"


@pytest.mark.asyncio
async def test_idioma_persists_and_invalidates_cache(admin_cog, mock_interaction, mock_bot, mocker):
    """/idioma guarda el modo, invalida la caché y resolve_lang refleja el cambio."""
    await mock_bot.init_mock_db()
    i18n.invalidate_lang_cache()
    guild_id = mock_interaction.guild_id

    mock_interaction.client.is_authorized_admin = mocker.AsyncMock(return_value=True)

    # Calentar la caché en español.
    assert await i18n.resolve_lang(mock_bot, guild_id, "periodic") == "es"

    choice = app_commands.Choice(name="English (todo)", value=i18n.MODE_EN_TOTAL)
    await admin_cog.idioma.callback(admin_cog, mock_interaction, choice)

    # Persistido en guild_config.
    row = await mock_bot.db.fetchone("SELECT language FROM guild_config WHERE guild_id = ?", (guild_id,))
    assert row["language"] == "en_total"

    # La caché se invalidó → resolve_lang devuelve inglés en ambos scopes.
    assert await i18n.resolve_lang(mock_bot, guild_id, "periodic") == "en"
    assert await i18n.resolve_lang(mock_bot, guild_id, "command") == "en"

    mock_interaction.response.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_idioma_denied_for_non_admin(admin_cog, mock_interaction, mock_bot, mocker):
    """Sin permisos de admin, /idioma no modifica nada."""
    await mock_bot.init_mock_db()
    guild_id = mock_interaction.guild_id

    mock_interaction.client.is_authorized_admin = mocker.AsyncMock(return_value=False)

    choice = app_commands.Choice(name="English", value=i18n.MODE_EN_TOTAL)
    await admin_cog.idioma.callback(admin_cog, mock_interaction, choice)

    row = await mock_bot.db.fetchone("SELECT language FROM guild_config WHERE guild_id = ?", (guild_id,))
    # No se creó/actualizó ninguna fila de idioma.
    assert row is None


async def test_wipe_cancel_keeps_data(admin_cog, mock_interaction, mock_bot, mocker):
    await mock_bot.init_mock_db()
    guild_id = mock_interaction.guild_id
    await mock_bot.db.execute("INSERT INTO todos (guild_id, tarea) VALUES (?, 'x')", (guild_id,))
    mock_interaction.client.is_authorized_admin = mocker.AsyncMock(return_value=True)

    await admin_cog.wipe_db.callback(admin_cog, mock_interaction)
    view = mock_interaction.response.send_message.call_args.kwargs["view"]
    await view.cancel_btn.callback(mock_interaction)

    assert await mock_bot.db.fetchall("SELECT 1 FROM todos WHERE guild_id = ?", (guild_id,))


async def test_wipe_covers_every_guild_table(mock_bot):
    """Una tabla nueva con guild_id debe añadirse a WIPE_TABLES (soporte se olvidó)."""
    await mock_bot.init_mock_db()
    rows = await mock_bot.db.fetchall(
        "SELECT m.name FROM sqlite_master m JOIN pragma_table_info(m.name) c "
        "WHERE m.type = 'table' AND c.name = 'guild_id'"
    )
    assert {r["name"] for r in rows} - set(WIPE_TABLES) == {"guild_config"}


def _ctx(mocker, user_id=5):
    ctx = mocker.MagicMock()
    ctx.author.id = user_id
    ctx.guild.id = 1
    ctx.send = mocker.AsyncMock()
    return ctx


async def test_sync_rejects_non_admins(mocker):
    bot = mocker.MagicMock(db=None)
    bot.is_authorized_admin = mocker.AsyncMock(return_value=False)
    bot.tree.sync = mocker.AsyncMock()
    for spec in (None, "clear", "global"):
        await Admin.sync.callback(Admin(bot), _ctx(mocker), spec)
    bot.tree.sync.assert_not_called()
    bot.tree.clear_commands.assert_not_called()


async def test_sync_global_only_for_bot_owner(mocker, monkeypatch):
    monkeypatch.delenv("BOT_OWNER_ID", raising=False)
    bot = mocker.MagicMock(db=None)
    bot.is_authorized_admin = mocker.AsyncMock(return_value=True)
    bot.is_owner = mocker.AsyncMock(return_value=False)
    bot.tree.sync = mocker.AsyncMock(return_value=[])

    await Admin.sync.callback(Admin(bot), _ctx(mocker), "global")
    bot.tree.sync.assert_not_called()

    ctx = _ctx(mocker)
    await Admin.sync.callback(Admin(bot), ctx, None)  # admin del servidor: sí
    bot.tree.sync.assert_awaited_once_with(guild=ctx.guild)


async def test_log_only_shows_own_guild(admin_cog, mock_interaction, mock_bot, mocker, tmp_path):
    guild_id = mock_interaction.guild_id
    mock_interaction.client.is_authorized_admin = mocker.AsyncMock(return_value=True)
    (tmp_path / "bot.log").write_text("x [INFO] EJECUCIÓN: ajeno\n", encoding="utf-8")
    (tmp_path / str(guild_id)).mkdir()
    (tmp_path / str(guild_id) / "server_event.log").write_text(
        "x [INFO] EJECUCIÓN: propio " + "a" * 3000 + "\n", encoding="utf-8"
    )
    await admin_cog.log.callback(admin_cog, mock_interaction)
    sent = mock_interaction.response.send_message.call_args.args[0]
    assert "propio" in sent and "ajeno" not in sent
    assert len(sent) <= 2000


async def test_inicio_ark_again_keeps_optional_settings(admin_cog, mock_interaction, mock_bot, mocker):
    """Repetirlo sin ``battlemetrics`` dejaba al bot sin servidores (y sin rol de admin)."""
    await mock_bot.init_mock_db()
    mocker.patch("cogs.admin.asyncio.sleep", mocker.AsyncMock())
    mock_interaction.user.guild_permissions.administrator = True

    def channel(cid):
        return mocker.MagicMock(id=cid, send=mocker.AsyncMock())

    async def run(sos, **extra):
        await admin_cog.inicio_ark.callback(
            admin_cog, mock_interaction, channel(sos), channel(2), channel(3), **extra
        )
        row = await mock_bot.db.fetchone(
            "SELECT sos_channel_id, admin_role_id, bot_owner_id, battlemetrics_urls FROM guild_config"
        )
        return tuple(row)

    first = {
        "rol_admin": mocker.Mock(id=8),
        "propietario_bot": mocker.Mock(id=9),
        "battlemetrics": "Fjo|1.1.1.1:1",
    }
    assert await run(1, **first) == (1, 8, 9, "Fjo|1.1.1.1:1")
    assert await run(5) == (5, 8, 9, "Fjo|1.1.1.1:1")
    changed = {
        "rol_admin": mocker.Mock(id=80),
        "propietario_bot": mocker.Mock(id=90),
        "battlemetrics": "Rag|2.2.2.2:2",
    }
    assert await run(5, **changed) == (5, 80, 90, "Rag|2.2.2.2:2")
