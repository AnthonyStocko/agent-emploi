"""Configuration fournie par l'agent chef : chargement, câblage protégé, jeton retiré, routes.

Lancement : python -m unittest test_config_chef -v
"""
import os
import unittest
import urllib.error
from unittest import mock

import config_chef


class ConfigChefTest(unittest.TestCase):
    def test_charge_et_retire_le_jeton(self):
        with mock.patch.dict(os.environ, {"HUB_URL": "http://agent-manager:8770", "AGENT_TOKEN": "agt_emploi_x",
                                          "PORT": "8765"}):
            n = config_chef.charger(demander=lambda u, j: {"valeurs": {"APP_USERNAME": "moi", "PORT": "1"}})
            self.assertEqual(n, 1)
            self.assertEqual((os.environ["APP_USERNAME"], os.environ["PORT"]), ("moi", "8765"))
            self.assertNotIn("AGENT_TOKEN", os.environ)

    def test_jeton_refuse_sans_insister(self):
        appels = []

        def demander(url, jeton):
            appels.append(1)
            raise urllib.error.HTTPError(url, 401, "non", {}, None)

        with mock.patch.dict(os.environ, {"HUB_URL": "http://x", "AGENT_TOKEN": "faux"}):
            self.assertEqual(config_chef.charger(essais=4, pause=0, demander=demander), 0)
        self.assertEqual(len(appels), 1)

    def test_schema_sans_valeur_ni_cablage(self):
        s = config_chef.schema()
        self.assertEqual(s["agent"], "emploi")
        for nom, champ in s["champs"].items():
            self.assertNotIn(nom, config_chef.CABLAGE)
            self.assertNotIn("valeur", champ)


if __name__ == "__main__":
    unittest.main()
