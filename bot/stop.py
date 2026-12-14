"""Arrêt définitif : annule tous les ordres et vend toutes les positions du compte Paper."""

import logging

from .config import Settings
from .main import Bot


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    bot = Bot(Settings())
    ok = bot.flatten("arrêt définitif demandé par l'utilisateur")
    bot.record("arret_definitif", tout_ferme=ok)


if __name__ == "__main__":
    main()
