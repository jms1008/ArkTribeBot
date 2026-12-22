"""Pertenencia del bot a los guilds de la base de datos.

La base de datos conserva la configuración de guilds de los que el bot ya salió
(lo echaron o se borró el servidor): sus dashboards y servidores A2S no deben
seguir consultándose, pero tampoco se borran sus datos por si vuelve.
"""

from __future__ import annotations


def bot_left_guild(bot, guild_id: int) -> bool:
    """True solo si es seguro afirmar que el bot ya no está en ``guild_id``.

    - Antes del primer READY la caché de guilds está vacía: no se sabe nada → False.
    - Un guild no disponible (caída de Discord) sigue en la caché con
      ``unavailable=True``: ``get_guild`` lo devuelve → False.
    - En un READY posterior (reconexión) discord.py vuelve a llenar la caché con
      los guilds del propio READY en el mismo paso en que la vacía, así que no hay
      un hueco en el que parezca que el bot no está en ninguno.
    """
    try:
        if not bot.is_ready():
            return False
    except Exception:
        return False
    return bot.get_guild(guild_id) is None
