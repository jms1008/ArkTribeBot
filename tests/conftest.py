import os
import sys

import discord
import pytest
from discord.ext import commands

# Asegurar que el entorno puede importar desde la raíz del proyecto
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


@pytest.fixture(autouse=True)
def _clear_i18n_cache():
    """La caché de modo de idioma de utils.i18n es global al proceso. Sin esto, el
    modo de un guild fijado por un test (ej. en_total) se filtra a otros tests que
    reutilizan el mismo guild_id (1234567890 del mock_interaction)."""
    from utils import i18n

    i18n.invalidate_lang_cache()
    yield
    i18n.invalidate_lang_cache()


@pytest.fixture(autouse=True)
def _no_battlemetrics(monkeypatch):
    """Sin red en los tests: cuando un test hace fallar A2S, server_status cae al
    fallback de Battlemetrics, que resolvía DNS y llamaba a su API real (lento y
    dependiente de internet). Aquí el fallback siempre falla como sin conexión.

    Se parchea a nivel de librería (socket / aiohttp) y no la función del cog:
    test_cog_loading recarga los cogs con load_extensions() y un parche sobre
    el módulo nuevo no alcanzaría a las funciones ya importadas del antiguo."""
    import socket

    import aiohttp

    def _no_dns(host, *args, **kwargs):
        raise OSError(f"DNS desactivado en tests ({host})")

    class _OfflineSession:
        def __init__(self, *args, **kwargs):
            raise aiohttp.ClientConnectionError("Red desactivada en tests")

    monkeypatch.setattr(socket, "gethostbyname", _no_dns)
    monkeypatch.setattr(aiohttp, "ClientSession", _OfflineSession)


@pytest.fixture(scope="session")
def schema_template(tmp_path_factory) -> str:
    """Base de datos con el esquema completo, creada UNA vez por sesión.

    Crear tablas + migraciones + índices cuesta ~400 ms; copiar el fichero,
    ~1 ms. Cada test recibe su propia copia, así que siguen aislados.
    """
    import asyncio

    import aiosqlite

    from db.schema import create_indexes, create_tables, run_migrations

    path = str(tmp_path_factory.mktemp("schema") / "template.db")

    async def _build():
        async with aiosqlite.connect(path) as db:
            await create_tables(db)
            await run_migrations(db)
            await create_indexes(db)
            await db.commit()

    asyncio.run(_build())
    return path


@pytest.fixture
async def mock_bot(tmp_path, schema_template):
    """Mock básico para representar al bot de Discord.

    - El esquema de la DB se carga desde ``db/schema.py`` (no copia divergente).
    - ``init_mock_db()`` (async) copia la plantilla con el esquema
      (``schema_template``) **y** abre ``bot.db`` (conexión persistente real)
      sobre un fichero temporal — los cogs migrados a la fase 3 SQLite la
      consultan directamente.
    """
    db_path = str(tmp_path / "mock.db")

    class MockBot(commands.Bot):
        def __init__(self):
            intents = discord.Intents.default()
            super().__init__(command_prefix="!", intents=intents)
            self.db_name = db_path
            self.db = None
            # log_filename lo consume Breeding.log_mutation para crear el FileHandler
            # por guild. En tests apuntamos a un fichero dentro de tmp_path.
            self.log_filename = str(tmp_path / "bot.log")

        @property
        def user(self):
            u = discord.Object(id=123)
            u.name = "TestBot"
            return u

        async def init_mock_db(self):
            """Copia la plantilla con el esquema + abre la conexión persistente (bot.db)."""
            import shutil

            from db.database import Database

            shutil.copyfile(schema_template, self.db_name)

            self.db = Database(self.db_name)
            await self.db.connect()

    bot = MockBot()
    yield bot
    if bot.db is not None:
        await bot.db.close()


@pytest.fixture
def mock_interaction(mocker):
    """Mock para discord.Interaction."""
    interaction = mocker.MagicMock(spec=discord.Interaction)
    interaction.guild_id = 1234567890
    interaction.channel_id = 987654321
    interaction.user = mocker.MagicMock(spec=discord.Member)
    interaction.user.id = 123456789
    interaction.user.name = "TestUser"
    interaction.response = mocker.AsyncMock()
    interaction.followup = mocker.AsyncMock()
    return interaction
