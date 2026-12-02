"""Configuration fournie par l'agent chef : plus de variables dans le fichier .env de l'agent emploi.

Au démarrage (app.py, avant l'import des autres modules), l'agent demande sa configuration à l'agent chef :
GET {HUB_URL}/agent/config avec son propre jeton AGENT_TOKEN. L'agent chef la garde chiffrée et ne lui donne que
la sienne. Les valeurs passent dans os.environ, en mémoire seulement : rien n'est écrit sur disque ni dans un journal.

Restent dans l'environnement du conteneur (câblage) : HUB_URL, AGENT_TOKEN, PORT, DATA_DIR, TZ.
AGENT_TOKEN est retiré de os.environ après usage : les sous-processus (Claude Code et ses outils) ne le voient pas.

Si l'agent chef ne répond pas, l'agent réessaie un moment, puis démarre avec son environnement seul (ancien mode,
le temps de la migration) : il affiche alors l'absence de configuration plutôt que de s'arrêter.

Quand une valeur change dans le tableau de bord, l'agent chef appelle POST /agent/config/recharger (HUB_TOKEN) :
l'agent s'arrête et Docker le redémarre (restart: unless-stopped) avec la nouvelle configuration.
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

ICI = os.path.dirname(os.path.abspath(__file__))
SCHEMA_FILE = os.path.join(ICI, "config.schema.json")
CABLAGE = {"HUB_URL", "AGENT_TOKEN", "PORT", "DATA_DIR", "TZ", "PATH", "HOME", "PYTHONPATH",
           "FORWARDED_ALLOW_IPS", "RENDER"}
NOM_VALIDE = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
ESSAIS = 12          # l'agent chef peut démarrer après l'agent emploi
PAUSE = 5            # secondes entre deux essais

etat = {"source": "environnement", "charges": 0, "erreur": ""}


def _demander(url, jeton, timeout=10):
    req = urllib.request.Request(url.rstrip("/") + "/agent/config", headers={
        "Authorization": "Bearer " + jeton, "User-Agent": "agent-emploi/config"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def charger(essais=ESSAIS, pause=PAUSE, demander=_demander):
    """Place la configuration de l'agent chef dans os.environ. Renvoie le nombre de valeurs chargées."""
    url = (os.environ.get("HUB_URL") or "").strip()
    jeton = (os.environ.pop("AGENT_TOKEN", "") or "").strip()
    if not url or not jeton:
        etat.update(source="environnement", erreur="HUB_URL ou AGENT_TOKEN absent : configuration de l'environnement.")
        return 0
    derniere = ""
    for i in range(max(1, essais)):
        try:
            donnees = demander(url, jeton)
            valeurs = donnees.get("valeurs") if isinstance(donnees, dict) else None
            if not isinstance(valeurs, dict):
                raise ValueError("réponse illisible")
            n = 0
            for nom, valeur in valeurs.items():
                if NOM_VALIDE.fullmatch(str(nom)) and nom not in CABLAGE and isinstance(valeur, str):
                    os.environ[nom] = valeur
                    n += 1
            etat.update(source="agent chef", charges=n, erreur="")
            print(f"Configuration : {n} valeur(s) reçue(s) de l'agent chef.", flush=True)
            return n
        except urllib.error.HTTPError as e:
            derniere = f"refusée par l'agent chef ({e.code})"
            if e.code in (401, 403, 404):
                break          # jeton faux ou agent chef trop ancien : inutile d'insister
        except Exception as e:   # agent chef pas encore démarré, réseau…
            derniere = type(e).__name__
        if i + 1 < essais:
            time.sleep(pause)
    etat.update(source="environnement", erreur=f"Configuration de l'agent chef indisponible ({derniere}).")
    print("Configuration : " + etat["erreur"] + " Démarrage avec l'environnement seul.", flush=True)
    return 0


def schema():
    with open(SCHEMA_FILE, encoding="utf-8") as f:
        return json.load(f)


def redemarrer(delai=1.0):
    """Arrête le processus après la réponse HTTP : Docker relance l'agent, qui relit sa configuration."""
    threading.Timer(delai, lambda: os._exit(0)).start()
