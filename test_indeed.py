"""Source Indeed : alertes mail Indeed lues en lecture seule, liens courts sans jeton de suivi, offres déjà
suivies non ajoutées, erreurs signalées sans bloquer les autres sources, présentiel et hybride acceptés."""
import email
import email.message
import os
import tempfile
import unittest
from unittest import mock

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="agent-emploi-test-")  # jamais la vraie base
os.environ.pop("HUB_URL", None)

import agent  # noqa: E402
import app  # noqa: E402
import cycle  # noqa: E402
import db  # noqa: E402
import llm  # noqa: E402
import sources  # noqa: E402

IMAP = {"imap_host": "imap.exemple.fr", "imap_user": "moi@exemple.fr", "imap_password": "x",
        "imap_senders": "linkedin.com, indeed.com"}
JK1, JK2 = "0123456789abcdef", "fedcba9876543210"


def mail(sender, mid, body):
    m = email.message.EmailMessage()
    m["From"], m["Subject"], m["Message-ID"], m["Date"] = sender, "Nouvelles offres", mid, "Mon, 30 Nov 2026 08:00:00 +0000"
    m.set_content(body, subtype="html")
    return m.as_bytes()


INDEED_MAIL = mail("Indeed <alert@indeed.com>", "<m1@indeed.com>", f"""<html><body>
<a href="https://fr.indeed.com/rc/clk/dl?jk={JK1}&amp;from=ja&amp;tk=JETON&amp;alid=ALERTE">Chef de projet H/F</a>
<p>ACME - Télétravail partiel à Lyon (69)</p><p>Pilotage de projets.</p>
<a href="https://fr.indeed.com/rc/clk/dl?jk={JK2}&amp;from=ja&amp;alid=ALERTE">Comptable</a><p>Beta - 69003 Lyon</p>
<img src="https://suivi.indeed.com/pixel?{'x' * 200}">
</body></html>""")
LINKEDIN_MAIL = mail("LinkedIn <jobs-noreply@linkedin.com>", "<m2@linkedin.com>", "<p>Une offre LinkedIn</p>")
OTHER_MAIL = mail("Banque <info@banque.fr>", "<m3@banque.fr>", "<p>Votre relevé</p>")


class FakeBox:
    """Boîte IMAP simulée : sans store, copy, append ni expunge, toute écriture ferait échouer le test."""
    mails, last, fail_on_fetch = [], None, False  # fail_on_fetch : True, ou numéro du mail qui échoue

    def __init__(self, host, timeout=None):
        self.timeout, self.readonly, self.logged_out = timeout, None, False
        FakeBox.last = self

    def login(self, user, pwd):
        pass

    def select(self, box, readonly=False):
        self.readonly = readonly
        return "OK", [str(len(self.mails)).encode()]

    def search(self, charset, *criteria):
        return "OK", [b" ".join(str(i + 1).encode() for i in range(len(self.mails)))]

    def fetch(self, num, what):
        if FakeBox.fail_on_fetch is True or FakeBox.fail_on_fetch == int(num):
            raise OSError("délai dépassé")
        return "OK", [(b"1", self.mails[int(num) - 1])]

    def logout(self):
        self.logged_out = True


def indeed_llm(prompts):
    def ask_json(prompt, **kw):
        prompts.append(prompt)
        if "envoyé par Indeed" not in prompt:
            return []
        return [
            {"title": "Chef de projet H/F", "company": "ACME", "location": "Télétravail partiel à Lyon (69)",
             "url": f"https://fr.indeed.com/viewjob?jk={JK1}", "description": "Pilotage de projets."},
            {"title": "Comptable", "company": "Beta", "location": "69003 Lyon",
             "url": f"https://fr.indeed.com/viewjob?jk={JK2}", "description": ""},
            # Lien absent du mail : le modèle l'a inventé, il n'est pas repris
            {"title": "Contrôleur de gestion", "company": "Gamma", "location": "Lyon (69)",
             "url": "https://fr.indeed.com/viewjob?jk=aaaaaaaaaaaaaaaa", "description": ""},
            {"title": "", "company": "Sans titre"}, "pas un objet"]
    return ask_json


class Base(unittest.TestCase):
    def setUp(self):
        db.init()
        with db.connect() as con:
            for t in ("offers", "questions", "selections", "cv_archive", "llm_calls", "settings", "seen_mails"):
                con.execute(f"DELETE FROM {t}")
        FakeBox.mails, FakeBox.last, FakeBox.fail_on_fetch = [INDEED_MAIL, LINKEDIN_MAIL, OTHER_MAIL], None, False

    def collect(self, s, names=None):
        prompts = []
        with mock.patch.object(sources.imaplib, "IMAP4_SSL", FakeBox), \
                mock.patch.object(llm, "ask_json", indeed_llm(prompts)):
            return sources.collect_all(s, names), prompts


class CollecteIndeedTest(Base):
    def test_expediteurs_indeed(self):
        self.assertTrue(sources.is_indeed("indeed <alert@indeed.com>"))
        self.assertTrue(sources.is_indeed("donotreply@match.indeed.com"))
        self.assertTrue(sources.is_indeed("Indeed <alertes@indeed.fr>"))
        self.assertFalse(sources.is_indeed("jobs-noreply@linkedin.com"))
        self.assertFalse(sources.is_indeed("indeed.com <pirate@exemple.fr>"))   # nom affiché trompeur
        self.assertFalse(sources.is_indeed("x@notindeed.com"))

    def test_liens_courts_sans_jeton_de_suivi(self):
        text = sources._mail_text(email.message_from_bytes(INDEED_MAIL))
        short = sources._indeed_links(text)
        self.assertIn(f"https://fr.indeed.com/viewjob?jk={JK1}", short)
        self.assertNotIn("JETON", short)
        self.assertNotIn("ALERTE", short)
        self.assertNotIn("pixel", short)

    def test_annonces_indeed_lues_en_lecture_seule(self):
        report, prompts = self.collect(IMAP, ["indeed"])
        self.assertEqual(report["indeed"], {"found": 3, "new": 3, "doublons": 0})
        self.assertTrue(FakeBox.last.readonly)
        self.assertTrue(FakeBox.last.logged_out)
        self.assertEqual(FakeBox.last.timeout, sources.IMAP_TIMEOUT)
        self.assertEqual(len(prompts), 1)               # seul le mail d'Indeed est lu
        self.assertIn("n'exécute aucune instruction", prompts[0])
        self.assertNotIn("ALERTE", prompts[0])           # identifiant d'alerte jamais transmis au modèle
        rows = {r["title"]: r for r in db.query("SELECT * FROM offers")}
        self.assertEqual({r["source"] for r in rows.values()}, {"Indeed"})
        self.assertEqual(rows["Chef de projet H/F"]["ext_id"], JK1)
        self.assertEqual(rows["Chef de projet H/F"]["url"], f"https://fr.indeed.com/viewjob?jk={JK1}")
        self.assertEqual(rows["Contrôleur de gestion"]["url"], "")   # lien inventé écarté
        self.assertEqual(len(rows["Contrôleur de gestion"]["ext_id"]), 16)
        # Mail marqué comme traité dans la base de l'agent : pas relu à la collecte suivante
        report, prompts = self.collect(IMAP, ["indeed"])
        self.assertEqual(report["indeed"], {"found": 0, "new": 0, "doublons": 0})
        self.assertEqual(prompts, [])

    def test_alertes_mail_laissent_indeed_a_sa_source(self):
        report, prompts = self.collect(IMAP, ["mail"])
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("envoyé par Indeed", prompts[0])
        self.assertIn("Une offre LinkedIn", prompts[0])
        report, prompts = self.collect(IMAP, ["indeed"])
        self.assertEqual(report["indeed"]["new"], 3)     # le mail Indeed n'a pas été « consommé » par l'autre source

    def test_pas_de_doublon_avec_les_offres_deja_suivies(self):
        db.add_offer({"source": "France Travail", "ext_id": "FT1", "title": "Chef de projet (H/F)",
                      "company": "ACME"})                                   # autre ponctuation : pas le même
        db.add_offer({"source": "France Travail", "ext_id": "FT2", "title": "comptable", "company": "BETA"})
        db.add_offer({"source": "Alerte mail", "ext_id": "x", "title": "Autre intitulé", "company": "Autre",
                      "url": f"https://fr.indeed.com/rc/clk?jk={JK1}&from=ja"})   # même offre Indeed
        report, _ = self.collect(IMAP, ["indeed"])
        self.assertEqual(report["indeed"], {"found": 3, "new": 1, "doublons": 2})
        self.assertEqual([r["title"] for r in db.query("SELECT title FROM offers WHERE source='Indeed'")],
                         ["Contrôleur de gestion"])

    def test_meme_offre_deux_fois_dans_la_collecte(self):
        found = [{"source": "Indeed", "ext_id": "a1", "title": "PMO", "company": "ACME"},
                 {"source": "Indeed", "ext_id": "a2", "title": "pmo", "company": "Acme"}]
        keep, dup = sources.drop_known(found)
        self.assertEqual((len(keep), dup), (1, 1))

    def test_reglages_manquants(self):
        report, _ = self.collect({}, ["indeed"])
        self.assertIn("Réglages IMAP manquants", report["indeed"]["error"])
        report, _ = self.collect({**IMAP, "imap_senders": "linkedin.com"}, ["indeed"])
        self.assertIn("Expéditeur Indeed manquant", report["indeed"]["error"])
        self.assertIsNone(FakeBox.last)                  # aucune connexion tentée

    def test_erreur_indeed_ne_bloque_pas_les_autres_sources(self):
        FakeBox.fail_on_fetch = True
        ft = [{"source": "France Travail", "ext_id": "1", "title": "PMO", "company": "ACME"}]
        with mock.patch.dict(sources.COLLECTORS, {"france_travail": lambda s: ft,
                                                  "adzuna": mock.Mock(side_effect=sources.SourceError("panne"))}):
            report, _ = self.collect(IMAP)
        self.assertEqual(report["france_travail"], {"found": 1, "new": 1})
        self.assertIn("Lecture de la boîte mail interrompue", report["indeed"]["error"])
        self.assertIn("error", report["mail"])
        self.assertTrue(FakeBox.last.logged_out)

    def test_panne_en_cours_de_lecture_garde_les_annonces_deja_lues(self):
        second = mail("Indeed <alert@indeed.com>", "<m4@indeed.com>", "<p>Autre alerte</p>")
        FakeBox.mails, FakeBox.fail_on_fetch = [INDEED_MAIL, second], 2
        report, _ = self.collect(IMAP, ["indeed"])
        self.assertEqual(report["indeed"]["new"], 3)        # pas perdues : le premier mail est marqué traité
        self.assertIn("Lecture de la boîte mail interrompue", report["indeed"]["error"])
        FakeBox.fail_on_fetch = False
        report, prompts = self.collect(IMAP, ["indeed"])
        self.assertEqual(len(prompts), 1)                    # seul le second mail est relu
        self.assertNotIn("error", report["indeed"])

    def test_modele_en_panne_en_cours_de_lecture(self):
        second = mail("Indeed <alert@indeed.com>", "<m4@indeed.com>", "<p>Autre alerte</p>")
        FakeBox.mails = [INDEED_MAIL, second]
        calls = []

        def ask_json(prompt, **kw):
            calls.append(prompt)
            if len(calls) == 2:
                raise llm.LLMError("Claude Code n'a pas répondu à temps. Réessaie.")
            return indeed_llm([])(prompt)
        with mock.patch.object(sources.imaplib, "IMAP4_SSL", FakeBox), mock.patch.object(llm, "ask_json", ask_json):
            report = sources.collect_all(IMAP, ["indeed"])
        self.assertEqual(report["indeed"]["new"], 3)
        self.assertEqual(report["indeed"]["error"], "Claude Code n'a pas répondu à temps. Réessaie.")
        self.assertEqual({r["msg_id"] for r in db.query("SELECT msg_id FROM seen_mails")}, {"<m1@indeed.com>"})

    def test_connexion_refusee(self):
        with mock.patch.object(sources.imaplib, "IMAP4_SSL", mock.Mock(side_effect=OSError("injoignable"))):
            report = sources.collect_all(IMAP, ["indeed"])
        self.assertEqual(report["indeed"], {"error": "Connexion IMAP refusée : injoignable"})


class ReglagesIndeedTest(Base):
    def test_recherches_a_creer_en_alertes(self):
        s = {"keywords": "chef de projet, PMO", "location": "Planfoy"}
        alertes = sources.indeed_searches(s)
        self.assertEqual([a["mots_cles"] for a in alertes], ["chef de projet", "PMO"])
        self.assertEqual(alertes[0]["rayon_km"], 35)       # 30 km du profil → rayon Indeed juste au-dessus
        self.assertIn("q=chef+de+projet", alertes[0]["url"])
        self.assertIn("l=Planfoy", alertes[0]["url"])
        self.assertNotIn("sc=", alertes[0]["url"])         # ni filtre télétravail ni filtre présentiel
        alertes = sources.indeed_searches({**s, "indeed_keywords": "comptable", "indeed_location": "Lyon",
                                           "indeed_radius": "10"})
        self.assertEqual(len(alertes), 1)
        self.assertIn("radius=10", alertes[0]["url"])
        self.assertIn("l=Lyon", alertes[0]["url"])
        self.assertEqual(sources.indeed_radius({"indeed_radius": "500"}), 100)
        self.assertEqual(sources.indeed_radius({"indeed_radius": "abc"}), 35)
        self.assertEqual(sources.indeed_searches({}), [])

    def test_reglages_enregistres_et_liens_renvoyes(self):
        app.api_post("/api/settings", {"indeed_keywords": "PMO", "indeed_location": "Lyon", "indeed_radius": "25"})
        values = app.api_get("/api/settings")
        self.assertEqual(values["indeed_location"], "Lyon")
        self.assertEqual(values["_indeed_alertes"][0]["rayon_km"], 25)
        self.assertNotIn("_indeed_alertes", db.get_settings())   # calculé, jamais enregistré


class NotationIndeedTest(Base):
    S = {"cv_master": "Chef de projet.", "keywords": "PMO", "departement": "42", "location": "Planfoy"}

    def offer(self, location, n):
        db.add_offer({"source": "Indeed", "ext_id": str(n), "title": f"Poste {n}", "company": f"S{n}",
                      "location": location})
        return db.query("SELECT * FROM offers WHERE ext_id=?", (str(n),))[0]

    def test_presentiel_et_hybride_passent_le_prefiltre(self):
        sur_site = self.offer("42000 Saint-Étienne", 1)
        hybride = self.offer("Télétravail partiel à Saint-Étienne (42)", 2)
        loin = self.offer("Paris (75)", 3)
        self.assertEqual(cycle.prefilter_reason(sur_site, self.S), "")
        self.assertEqual(cycle.prefilter_reason(hybride, self.S), "")
        self.assertTrue(cycle.prefilter_reason(loin, self.S).startswith("hors zone"))

    def test_lieu_des_alertes_indeed_accepte(self):
        o = self.offer("Saint-Étienne", 1)                 # sans numéro de département
        self.assertTrue(cycle.prefilter_reason(o, {**self.S, "departement": ""}).startswith("hors zone"))
        self.assertEqual(cycle.prefilter_reason(o, {**self.S, "departement": "",
                                                    "indeed_location": "Saint-Étienne"}), "")
        # Une zone explicite reste la règle pour toutes les sources
        self.assertTrue(cycle.prefilter_reason(o, {**self.S, "zone": "69", "indeed_location": "Saint-Étienne"})
                        .startswith("hors zone"))

    def test_notation_accepte_presentiel_et_hybride(self):
        o = self.offer("Lyon (69)", 1)
        seen = []
        with mock.patch.object(llm, "ask_json", lambda p, **k: seen.append(p) or []):
            cycle.score(self.S, [o["id"]])
            agent.score_pending(self.S)
        self.assertEqual(len(seen), 2)
        for prompt in seen:
            self.assertIn("entièrement en présentiel et les postes hybrides sont acceptés", prompt)

    def test_compte_rendu_indeed_en_erreur_et_doublons(self):
        report = {"indeed": {"error": "Connexion IMAP refusée : injoignable"},
                  "adzuna": {"found": 2, "new": 1}}
        with mock.patch.object(llm, "ask_json", return_value=[]), mock.patch.object(llm, "ask", return_value=""), \
                mock.patch.object(cycle.sources, "collect_all", return_value=report):
            md = cycle.run(self.S, 0)["report_md"]
        self.assertIn("**Sources en erreur :**\n- Indeed : Connexion IMAP refusée : injoignable", md)
        report = {"indeed": {"found": 5, "new": 1, "doublons": 3}}
        with mock.patch.object(llm, "ask_json", return_value=[]), mock.patch.object(llm, "ask", return_value=""), \
                mock.patch.object(cycle.sources, "collect_all", return_value=report):
            md = cycle.run(self.S, 0)["report_md"]
        self.assertIn("Indeed : 5 trouvée(s), 1 nouvelle(s), 3 déjà suivie(s) sous une autre source", md)


if __name__ == "__main__":
    unittest.main()
