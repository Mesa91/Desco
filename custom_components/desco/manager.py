"""Stato e operazioni di Desco."""
from __future__ import annotations

import copy
from functools import partial
import json
import logging
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import gemini, planner
from .const import (
    CONF_GEMINI_KEY,
    CONF_GEMINI_MODEL,
    CONF_NOTIFY,
    CONF_NOTIFY_TIME,
    CONF_TODO_ENTITY,
    DEFAULT_NOTIFY_TIME,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_TODO_ENTITY,
    EVENT_UPDATED,
    STORAGE_KEY,
    STORAGE_VERSION,
    trova_lista_spesa,
)

_LOGGER = logging.getLogger(__name__)

CAMPI_IMPOSTAZIONI = set(planner.DEFAULT_SETTINGS)
ORDINE_CAT = {"proteina": 0, "carboidrato": 1, "verdura": 2, "unico": 3}
MAX_ARCHIVIO = 104  # settimane conservate nello storico (2 anni)


class DescoManager:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.data: dict[str, Any] = {}
        self.builtin: list[dict] = []
        self.lib: dict[str, dict] = {}
        self._listeners: list[Callable[[], None]] = []
        self._annulla: list[dict] = []  # istantanee del menu per «Annulla» (solo in memoria)
        self.su_impostazioni = None  # richiamata dopo il salvataggio delle preferenze

    # ------------------------------------------------------------------ opzioni

    def opt(self, key: str, default: Any = None) -> Any:
        return self.entry.options.get(key, self.entry.data.get(key, default))

    @property
    def gemini_attivo(self) -> bool:
        return bool(self.opt(CONF_GEMINI_KEY))

    @property
    def todo_entity(self) -> str:
        scelta = self.opt(CONF_TODO_ENTITY) or DEFAULT_TODO_ENTITY
        return trova_lista_spesa(self.hass, scelta) or scelta

    @property
    def settings(self) -> dict:
        return planner.unisci_impostazioni(self.data.get("settings"))

    # ------------------------------------------------------------------ persistenza

    async def async_load(self) -> None:
        path = Path(__file__).parent / "data" / "ricettario.json"
        raw = await self.hass.async_add_executor_job(path.read_text, "utf-8")
        self.builtin = json.loads(raw)["componenti"]
        self.data = await self._store.async_load() or {}
        self.data.setdefault("settings", dict(planner.DEFAULT_SETTINGS))
        self.data.setdefault("custom", [])
        self.data.setdefault("disabilitati", [])
        self.data.setdefault("piano", None)
        self.data.setdefault("storico", [])
        self.data.setdefault("spesa_inviata", [])
        self.data.setdefault("archivio", [])
        self.data.setdefault("voti", {})
        self.data.setdefault("dispensa", [])
        self.data.setdefault("desideri", [])  # piatti che volete nel prossimo menu: [{id, tipo}]
        self._ricostruisci()

    def _ricostruisci(self) -> None:
        self.lib = planner.costruisci_libreria(
            self.builtin, self.data["custom"], self.data["disabilitati"], self.data.get("voti"),
            self.data.get("dispensa"))

    async def _salva(self, piano_cambiato: bool = False) -> None:
        piano = self.data.get("piano")
        if piano_cambiato and piano and piano.get("stato") == "approvato":
            piano["spesa_da_aggiornare"] = True  # il menu è cambiato dopo l'approvazione
        await self._store.async_save(self.data)
        if piano_cambiato:
            self.hass.bus.async_fire(EVENT_UPDATED, {"settimana": (self.data.get("piano") or {}).get("settimana")})
        for cb in list(self._listeners):
            cb()

    @callback
    def async_add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb)

    # ------------------------------------------------------------------ viste

    def _settimana(self) -> date | None:
        piano = self.data.get("piano")
        return date.fromisoformat(piano["settimana"]) if piano else None

    def _pasti(self) -> list[dict]:
        return (self.data.get("piano") or {}).get("pasti", [])

    def stato(self, con: list[str] | None = None) -> dict:
        """Stato per il pannello. Ricettario e storico (pesanti) solo se richiesti in `con`."""
        con = set(con or [])
        piano = self.data.get("piano")
        pasti_info = []
        if piano:
            lun = date.fromisoformat(piano["settimana"])
            legami = planner.legami_avanzi(piano["pasti"])
            for idx, p in enumerate(piano["pasti"]):
                g = lun + timedelta(days=p["giorno"])
                info = planner.info_pasto(p, self.lib)
                for pos, d in enumerate(info["dettagli"]):
                    d["legame"] = legami.get((idx, pos))
                    if d["id"]:
                        d["voto"] = self.lib[d["id"]].get("voto", 0)
                        d["scongela"] = self.lib[d["id"]].get("scongela")
                ric = p.get("ricetta")
                ricetta_valida = bool(ric and ric.get("firma") == self._firma(p))
                non_trasp = []
                if p["tipo"] == "pranzo":
                    non_trasp = [d["nome"] for d in info["dettagli"]
                                 if d["id"] and (not planner.asporto_ok(self.lib[d["id"]], self.settings["microonde"])
                                                 or not planner.pesce_ok_a_pranzo(self.lib[d["id"]], self.settings))]
                pasti_info.append({
                    **p,
                    "idx": idx,
                    "data": g.isoformat(),
                    "nome_giorno": planner.GIORNI[p["giorno"]],
                    "non_trasportabile": non_trasp,
                    **info,
                    "ricetta": ric if ricetta_valida else None,
                })
        oggi = dt_util.now().date()
        return {
            "settings": self.settings,
            "piano": {**piano, "pasti": pasti_info} if piano else None,
            "settimana_predefinita": self._settimana_di_lavoro(oggi).isoformat(),
            "oggi": oggi.isoformat(),
            "ricettario": sorted(self.lib.values(), key=lambda c: (ORDINE_CAT.get(c["cat"], 9), planner.normalizza(c["nome"])))
            if "ricettario" in con else None,
            "n_ricettario": len(self.lib),
            "gemini": self.gemini_attivo,
            "todo_entity": self.todo_entity,
            "todo_ok": self.hass.states.get(self.todo_entity) is not None,
            "liste_todo": sorted(self.hass.states.async_entity_ids("todo")),
            "spesa": planner.lista_spesa(self._pasti(), self.lib, dispensa=self.data["dispensa"]) if piano else [],
            "dispensa": self.data["dispensa"],
            "annullabile": len(self._annulla),
            "conteggi": planner.conta_macro(self._pasti(), self.lib) if piano else {},
            "obiettivi_scalati": planner.obiettivi_scalati(self.settings, len(self._pasti()) or 10),
            "archivio": self.data["archivio"] if "archivio" in con else None,
            "n_archivio": len(self.data["archivio"]),
            "preparazioni": planner.preparazioni(self._pasti(), self.lib) if piano else [],
            "notifiche": bool(self.opt(CONF_NOTIFY)),
            "servizi_notifica": list(self.opt(CONF_NOTIFY) or []),
            "promemoria": self.promemoria() if piano else None,
            "desideri": [{**d, "nome": self.lib[d["id"]]["nome"], "cat": self.lib[d["id"]].get("cat")}
                         for d in self.data["desideri"] if d["id"] in self.lib],
        }

    def pasto_del(self, giorno: date, tipo: str) -> dict | None:
        piano = self.data.get("piano")
        if not piano:
            return None
        lun = date.fromisoformat(piano["settimana"])
        delta = (giorno - lun).days
        for p in piano["pasti"]:
            if p["giorno"] == delta and p["tipo"] == tipo:
                return {**p, **planner.info_pasto(p, self.lib)}
        return None

    # ------------------------------------------------------------------ piano

    # ------------------------------------------------------------------ annulla

    def _foto(self) -> None:
        """Salva il menu com'è ora, prima di cambiarlo."""
        self._annulla.append({"piano": copy.deepcopy(self.data.get("piano")),
                              "storico": list(self.data.get("storico", [])),
                              "archivio": copy.deepcopy(self.data.get("archivio", []))})
        del self._annulla[:-15]

    async def annulla(self) -> None:
        if not self._annulla:
            raise HomeAssistantError("Niente da annullare")
        foto = self._annulla.pop()
        self.data["piano"] = foto["piano"]
        self.data["storico"] = foto["storico"]
        self.data["archivio"] = foto["archivio"]
        await self._salva(piano_cambiato=True)

    async def genera(self, settimana: str | None = None) -> None:
        oggi = dt_util.now().date()
        if settimana in (None, "", "auto"):
            lun = self._settimana_di_lavoro(oggi)
        elif settimana == "corrente":
            lun = planner.lunedi_di(oggi)
        elif settimana == "prossima":
            lun = planner.lunedi_di(oggi) + timedelta(days=7)
        else:
            lun = planner.lunedi_di(date.fromisoformat(settimana))
        precedente = self.data.get("piano")
        if precedente and precedente.get("settimana", "") > lun.isoformat():
            # mai buttare nello storico un menu di una settimana che deve ancora arrivare
            raise HomeAssistantError(
                f"C'è già il menu della settimana del {date.fromisoformat(precedente['settimana']):%d/%m}: "
                "rigeneralo da lì invece di tornare indietro")
        self._foto()
        bloccati = []
        if precedente and precedente.get("settimana") == lun.isoformat():
            # rigenerando la stessa settimana si tengono i pasti bloccati
            bloccati = [p for p in precedente["pasti"] if p.get("bloccato")]
        elif precedente:
            self.data["storico"] = [c for p in precedente["pasti"] for c in p.get("componenti", []) if c]
            self._archivia(precedente)
        nuova_settimana = not precedente or precedente.get("settimana") != lun.isoformat()
        richiesti = [d for d in self.data["desideri"] if d["id"] in self.lib]
        pasti, avvisi = await self.hass.async_add_executor_job(
            partial(planner.genera_settimana, self.lib, self.settings, lun, self._storico(lun), bloccati,
                    richiesti=richiesti)
        )
        self.data["piano"] = {
            "settimana": lun.isoformat(),
            "pasti": pasti,
            "avvisi": avvisi,
            "generato": dt_util.now().isoformat(),
            "stato": "proposta",  # diventa «approvato» quando la famiglia dà l'ok
        }
        await self._salva(piano_cambiato=True)
        if nuova_settimana:
            await self.pulisci_spesa()

    def _storico(self, lun: date) -> dict[str, float]:
        """Quanto penalizzare i piatti già mangiati: molto se della settimana scorsa, meno andando indietro.
        Così in un mese le cose non si ripetono."""
        pesi = (0.25, 0.5, 0.75)
        prima = sorted((w for w in self.data.get("archivio", []) if w["settimana"] < lun.isoformat()),
                       key=lambda w: w["settimana"], reverse=True)[:len(pesi)]
        out: dict[str, float] = {}
        for peso, w in zip(pesi, prima):
            for p in w.get("pasti", []):
                for c in p.get("componenti", []):
                    if c:
                        out[c] = min(out.get(c, 1.0), peso) * (0.85 if c in out else 1.0)
        if not prima:
            out = {c: 0.45 for c in self.data.get("storico", [])}
        return out

    def _settimana_di_lavoro(self, oggi: date) -> date:
        """La settimana su cui si lavora: quella predefinita, o quella del menu se è già più avanti
        (es. il venerdì sera, quando è arrivato il menu della prossima settimana)."""
        pred = planner.settimana_predefinita(oggi)
        piano = self.data.get("piano")
        if piano and piano.get("settimana", "") > pred.isoformat():
            return date.fromisoformat(piano["settimana"])
        return pred

    def _richiedi_piano(self, idx: int) -> None:
        if not self.data.get("piano"):
            raise HomeAssistantError("Nessun menu: genera prima la settimana")
        if not 0 <= idx < len(self._pasti()):
            raise HomeAssistantError("Pasto non trovato")

    async def rigenera_pasto(self, idx: int) -> None:
        self._richiedi_piano(idx)
        self._foto()
        self.data["piano"]["pasti"] = planner.rigenera_pasto(
            self.lib, self.settings, self._settimana(), self._pasti(), idx, self._storico(self._settimana()))
        await self._salva(piano_cambiato=True)

    async def rigenera_componente(self, idx: int, pos: int) -> None:
        self._richiedi_piano(idx)
        self._foto()
        self.data["piano"]["pasti"] = planner.rigenera_componente(
            self.lib, self.settings, self._settimana(), self._pasti(), idx, pos, self._storico(self._settimana()))
        await self._salva(piano_cambiato=True)

    async def imposta_componente(self, idx: int, pos: int, comp_id: str) -> None:
        """Scelta manuale di un componente da parte dell'utente."""
        self._richiedi_piano(idx)
        if comp_id not in self.lib:
            raise HomeAssistantError("Piatto sconosciuto")
        self._foto()
        pasto = self._pasti()[idx]
        if self.lib[comp_id]["cat"] == "unico":
            pasto["componenti"] = [comp_id]
        else:
            comps = list(pasto.get("componenti", []))
            if len(comps) == 1 and self.lib.get(comps[0], {}).get("cat") == "unico":
                comps = [None, None, None]
            pos = planner.CATEGORIE.index(self.lib[comp_id]["cat"])
            while len(comps) < 3:
                comps.append(None)
            comps[pos] = comp_id
            pasto["componenti"] = comps
        await self._salva(piano_cambiato=True)

    async def sposta(self, da: int, a: int) -> None:
        """Scambia due pasti (trascinamento): i piatti si spostano, le porzioni restano dello slot."""
        self._richiedi_piano(da)
        self._richiedi_piano(a)
        if da == a:
            return
        self._foto()
        pasti = self._pasti()
        for campo in ("componenti", "bloccato", "ricetta"):
            pasti[da][campo], pasti[a][campo] = pasti[a].get(campo), pasti[da].get(campo)
        await self._salva(piano_cambiato=True)

    # ------------------------------------------------------------------ storico

    def _istantanea(self, piano: dict) -> dict:
        """Copia leggibile di una settimana: conserva i nomi anche se un piatto viene poi eliminato."""
        pasti = []
        for p in piano.get("pasti", []):
            info = planner.info_pasto(p, self.lib)
            pasti.append({
                "giorno": p["giorno"], "tipo": p["tipo"], "porzioni": p.get("porzioni", 1),
                "componenti": p.get("componenti", []),
                "titolo": info["titolo"], "minuti": info["minuti"], "costo": info["costo"],
                "dettagli": [{"id": d["id"], "nome": d["nome"], "cat": d["cat"]} for d in info["dettagli"]],
            })
        return {
            "settimana": piano["settimana"],
            "pasti": pasti,
            "conteggi": planner.conta_macro(piano.get("pasti", []), self.lib),
            "archiviato": dt_util.now().isoformat(),
        }

    def _archivia(self, piano: dict | None) -> None:
        if not piano or not piano.get("pasti"):
            return
        foto = self._istantanea(piano)
        arch = [w for w in self.data["archivio"] if w["settimana"] != foto["settimana"]]
        arch.insert(0, foto)
        arch.sort(key=lambda w: w["settimana"], reverse=True)
        self.data["archivio"] = arch[:MAX_ARCHIVIO]

    async def riusa(self, settimana_archivio: str) -> None:
        """Ripropone una settimana dello storico come menu della prossima settimana da cucinare."""
        vecchia = next((w for w in self.data["archivio"] if w["settimana"] == settimana_archivio), None)
        if not vecchia:
            raise HomeAssistantError("Settimana non trovata nello storico")
        lun = self._settimana_di_lavoro(dt_util.now().date())
        self._foto()
        attuale = self.data.get("piano")
        if attuale and attuale.get("settimana") != lun.isoformat():
            self._archivia(attuale)
        slots = planner.slot_settimana(self.settings)
        per_slot = {(p["giorno"], p["tipo"]): p for p in vecchia["pasti"]}
        pasti = []
        for sl in slots:
            src = per_slot.get((sl["giorno"], sl["tipo"]))
            comps = [c if c in self.lib else None for c in (src or {}).get("componenti", [])]
            pasti.append({**sl, "componenti": comps or [None, None, None], "bloccato": False})
        self.data["piano"] = {
            "settimana": lun.isoformat(), "pasti": pasti, "avvisi": [],
            "generato": dt_util.now().isoformat(), "da_storico": settimana_archivio,
        }
        await self._salva(piano_cambiato=True)

    async def elimina_archivio(self, settimana: str) -> None:
        self.data["archivio"] = [w for w in self.data["archivio"] if w["settimana"] != settimana]
        await self._salva()

    async def blocca(self, idx: int, bloccato: bool) -> None:
        self._richiedi_piano(idx)
        self._pasti()[idx]["bloccato"] = bool(bloccato)
        await self._salva()

    async def svuota(self) -> None:
        self._foto()
        self.data["piano"] = None
        await self._salva(piano_cambiato=True)

    # ------------------------------------------------------------------ impostazioni e ricettario

    async def salva_impostazioni(self, nuove: dict) -> None:
        s = self.settings
        for k, v in nuove.items():
            if k in CAMPI_IMPOSTAZIONI:
                s[k] = v
        s["esclusi"] = sorted({str(e).strip().lower() for e in s.get("esclusi", []) if str(e).strip()})
        s["max_minuti"] = max(5, min(120, int(s["max_minuti"])))
        s["quota_piatti_unici"] = max(0.0, min(1.0, float(s["quota_piatti_unici"])))
        s["porzioni_pranzo"] = max(1, min(8, int(s["porzioni_pranzo"])))
        s["porzioni_cena"] = max(1, min(8, int(s["porzioni_cena"])))
        if s["budget"] not in planner.PESO_COSTO:
            s["budget"] = "economico"
        s["cene_doppie"] = max(0, min(4, int(s.get("cene_doppie", 2) or 0)))
        s["pranzo_solo_tonno"] = bool(s.get("pranzo_solo_tonno", True))
        s["pranzo_niente_brodi"] = bool(s.get("pranzo_niente_brodi", True))
        s["auto_genera"] = bool(s.get("auto_genera", True))
        s["promemoria_serale"] = bool(s.get("promemoria_serale", True))
        s["auto_giorno"] = max(0, min(6, int(s.get("auto_giorno", 4))))
        try:
            hh, mm = str(s.get("auto_ora", "21:00")).split(":")[:2]
            s["auto_ora"] = f"{max(0, min(23, int(hh))):02d}:{max(0, min(59, int(mm))):02d}"
        except ValueError:
            s["auto_ora"] = "21:00"
        s["obiettivi"] = {k: max(0, min(10, int(round(float(v)))))
                          for k, v in {**planner.OBIETTIVI_DEFAULT, **(s.get("obiettivi") or {})}.items()
                          if k in planner.OBIETTIVI_DEFAULT}
        if not sum(s["obiettivi"].values()):
            s["obiettivi"] = dict(planner.OBIETTIVI_DEFAULT)
        s["giorni"] = sorted({int(g) for g in s.get("giorni", []) if 0 <= int(g) <= 6}) or [0, 1, 2, 3, 4]
        self.data["settings"] = s
        await self._salva()
        if self.su_impostazioni:
            self.su_impostazioni()

    async def salva_componente(self, comp: dict) -> dict:
        nome = str(comp.get("nome", "")).strip()
        cat = comp.get("cat")
        if not nome or cat not in ("proteina", "carboidrato", "verdura", "unico"):
            raise HomeAssistantError("Servono almeno nome e categoria")
        cid = comp.get("id") or "p_" + (re.sub(r"[^a-z0-9]+", "_", planner.normalizza(nome)).strip("_")[:40] or "piatto")
        base, n = cid, 2
        if not comp.get("id"):
            while cid in self.lib:
                cid, n = f"{base}_{n}", n + 1
        pulito = {
            "id": cid,
            "nome": nome[:80],
            "cat": cat,
            "gruppo": comp.get("gruppo") or None,
            "minuti": max(0, min(180, int(comp.get("minuti") or 0))),
            "costo": max(1, min(3, int(comp.get("costo") or 1))),
            "asporto": comp.get("asporto") if comp.get("asporto") in ("freddo", "caldo", "no") else "no",
            "ingredienti": [
                ({"nome": str(i["nome"]).strip(), "dispensa": True} if i.get("dispensa") else
                 {"nome": str(i["nome"]).strip(), "q": float(i.get("q") or 0), "u": i.get("u") or "g"})
                for i in comp.get("ingredienti", []) if str(i.get("nome", "")).strip()
            ],
            "prep": str(comp.get("prep", ""))[:1000],
            "origine": comp.get("origine") if comp.get("origine") in ("gemini", "personale") else "personale",
        }
        if cat == "unico":
            pulito["gruppo_carbo"] = comp.get("gruppo_carbo") or "cereali"
        if comp.get("anticipo"):
            pulito["anticipo"] = True
        if comp.get("brodoso"):
            pulito["brodoso"] = True
        if comp.get("scongela"):
            pulito["scongela"] = str(comp["scongela"])[:60] if isinstance(comp["scongela"], str) else nome.lower()
        if comp.get("stagione"):
            pulito["stagione"] = sorted({int(m) for m in comp["stagione"] if 1 <= int(m) <= 12})
        self.data["custom"] = [c for c in self.data["custom"] if c["id"] != cid] + [pulito]
        self._ricostruisci()
        await self._salva()
        return pulito

    async def elimina_componente(self, cid: str) -> None:
        self.data["custom"] = [c for c in self.data["custom"] if c["id"] != cid]
        self._ricostruisci()
        await self._salva()

    async def attiva_componente(self, cid: str, attivo: bool) -> None:
        off = set(self.data["disabilitati"])
        (off.discard if attivo else off.add)(cid)
        self.data["disabilitati"] = sorted(off)
        self._ricostruisci()
        await self._salva()

    # ------------------------------------------------------------------ dispensa

    async def dispensa(self, azione: str, nome: str = "") -> None:
        voci = list(self.data.get("dispensa", []))
        nome = " ".join(str(nome).strip().lower().split())[:60]
        if azione == "aggiungi" and nome:
            if not any(planner.normalizza(v) == planner.normalizza(nome) for v in voci):
                voci.append(nome)
        elif azione == "togli":
            voci = [v for v in voci if planner.normalizza(v) != planner.normalizza(nome)]
        elif azione == "svuota":
            voci = []
        self.data["dispensa"] = sorted(voci)
        self._ricostruisci()
        await self._salva()

    # ------------------------------------------------------------------ voti

    async def vota(self, cid: str, voto: int) -> None:
        if cid not in self.lib:
            raise HomeAssistantError("Piatto sconosciuto")
        voti = dict(self.data.get("voti", {}))
        if voto:
            voti[cid] = 1 if voto > 0 else -1
        else:
            voti.pop(cid, None)
        self.data["voti"] = voti
        self._ricostruisci()
        await self._salva()

    # ------------------------------------------------------------------ ricetta completa

    @staticmethod
    def _firma(p: dict) -> str:
        return "|".join(str(c) for c in p.get("componenti", [])) + f"#{p.get('porzioni', 1)}"

    async def ricetta(self, idx: int, rifai: bool = False) -> dict:
        self._richiedi_piano(idx)
        p = self._pasti()[idx]
        vecchia = p.get("ricetta")
        if vecchia and not rifai and vecchia.get("firma") == self._firma(p):
            return vecchia
        info = planner.info_pasto(p, self.lib)
        legami = planner.legami_avanzi(self._pasti())
        avanzi = [d["nome"] for pos, d in enumerate(info["dettagli"]) if legami.get((idx, pos)) == "avanzo"]
        try:
            r = await gemini.ricetta_pasto(
                async_get_clientsession(self.hass), self.opt(CONF_GEMINI_KEY, ""),
                self._modello(),
                [d for d in info["dettagli"] if d["id"]], int(p.get("porzioni", 1)),
                p["tipo"] == "pranzo", bool(self.settings["microonde"]), avanzi, self._modello_cambiato,
            )
        except gemini.GeminiError as err:
            raise HomeAssistantError(str(err)) from err
        r["firma"] = self._firma(p)
        p["ricetta"] = r
        await self._salva()
        return r

    # ------------------------------------------------------------------ promemoria serale

    def promemoria(self, oggi: date | None = None) -> dict | None:
        """Cosa fare stasera per domani. None se domani non c'è nulla nel menu."""
        oggi = oggi or dt_util.now().date()
        domani = oggi + timedelta(days=1)
        piano = self.data.get("piano")
        if not piano:
            return None
        lun = date.fromisoformat(piano["settimana"])
        pasti = piano["pasti"]
        legami = planner.legami_avanzi(pasti)
        idx_di = {(p["giorno"], p["tipo"]): i for i, p in enumerate(pasti)}
        g_dom = (domani - lun).days
        g_oggi = (oggi - lun).days
        if (g_dom, "pranzo") not in idx_di and (g_dom, "cena") not in idx_di:
            return None
        righe: list[str] = []
        breve: list[str] = []
        nome = lambda cid: self.lib.get(cid, {}).get("nome", cid)  # noqa: E731

        i_pr = idx_di.get((g_dom, "pranzo"))
        if i_pr is not None:
            pr = pasti[i_pr]
            info = planner.info_pasto(pr, self.lib)
            righe.append(f"🥡 Pranzo di domani: {info['titolo']}")
            avanzi = [nome(c) for pos, c in enumerate(pr["componenti"]) if legami.get((i_pr, pos)) == "avanzo"]
            if avanzi:
                righe.append(f"🍲 Stasera cucina il doppio di: {', '.join(avanzi)} e mettine una porzione nel contenitore")
                breve.append(f"doppio {', '.join(a.lower() for a in avanzi)}")
            anticipabili = [nome(c) for pos, c in enumerate(pr["componenti"])
                            if c and self.lib.get(c, {}).get("anticipo") and legami.get((i_pr, pos)) != "avanzo"]
            sessione_domani = {0: "domenica", 3: "mercoledi"}.get(domani.weekday())
            if anticipabili and not sessione_domani:
                righe.append(f"⏱ Si può preparare già stasera: {', '.join(anticipabili)}")
                if not breve:
                    breve.append("prepara " + ", ".join(a.lower() for a in anticipabili))
        cena_oggi = idx_di.get((g_oggi, "cena"))
        if cena_oggi is not None:
            doppi = [nome(c) for pos, c in enumerate(pasti[cena_oggi]["componenti"])
                     if legami.get((cena_oggi, pos)) == "doppio"]
            if doppi and not any("doppio" in b for b in breve):
                righe.append(f"🍲 Stasera cucina il doppio di: {', '.join(doppi)}")
        da_scongelare = []
        for tipo in ("pranzo", "cena"):
            i = idx_di.get((g_dom, tipo))
            if i is None:
                continue
            for c in pasti[i]["componenti"]:
                sc = self.lib.get(c, {}).get("scongela") if c else None
                if sc:
                    da_scongelare.append(f"{sc} (per {'il pranzo' if tipo == 'pranzo' else 'la cena'})")
        if da_scongelare:
            righe.append(f"🧊 Sposta dal freezer al frigo: {', '.join(da_scongelare)}")
            breve.append("scongela " + ", ".join(s.split(" (")[0] for s in da_scongelare))
        sessione = {0: "domenica", 3: "mercoledi"}.get(domani.weekday())
        if sessione:
            prep = [v for v in planner.preparazioni(pasti, self.lib) if v["sessione"] == sessione]
            if prep:
                righe.append("👩‍🍳 Preparazione in anticipo: " + ", ".join(
                    f"{v['nome'].lower()} ({v['porzioni']} porz.)" for v in prep))
                breve.append("preparazione in anticipo")
        return {
            "titolo": f"Desco · domani {planner.GIORNI[domani.weekday()].lower()}",
            "testo": "\n".join(righe),
            "breve": ("Stasera: " + " · ".join(breve)) if breve else "Niente da preparare stasera",
        }

    async def invia_promemoria(self, forza: bool = False) -> dict:
        servizi = self.opt(CONF_NOTIFY) or []
        if not forza and not self.settings.get("promemoria_serale", True):
            return {"inviato": False}
        if not servizi:
            raise HomeAssistantError("Nessun servizio di notifica: sceglilo in Impostazioni → Dispositivi e servizi → Desco → Configura")
        prom = self.promemoria()
        if not prom:
            if not forza:
                return {"inviato": False}
            prom = {"titolo": "Desco", "testo": "Domani non c'è nulla nel menu.", "breve": ""}
        for srv in servizi:
            dominio, _, nome = srv.partition(".")
            if dominio != "notify" or not nome:
                continue
            await self.hass.services.async_call(
                "notify", nome, {"title": prom["titolo"], "message": prom["testo"]}, blocking=True)
        return {"inviato": True, "servizi": servizi}

    def orario_promemoria(self) -> tuple[int, int]:
        h, m, *_ = (str(self.opt(CONF_NOTIFY_TIME) or DEFAULT_NOTIFY_TIME) + ":0:0").split(":")
        return int(h), int(m)

    # ------------------------------------------------------------------ Gemini

    def _modello(self) -> str:
        scelto = self.opt(CONF_GEMINI_MODEL) or DEFAULT_GEMINI_MODEL
        # se il modello scelto è stato ritirato da Google, si usa quello trovato al suo posto
        sost = self.data.get("gemini_sostituto") or {}
        return sost.get("nuovo") if sost.get("vecchio") == scelto else scelto

    def _modello_cambiato(self, nuovo: str) -> None:
        self.data["gemini_sostituto"] = {"vecchio": self.opt(CONF_GEMINI_MODEL) or DEFAULT_GEMINI_MODEL, "nuovo": nuovo}
        self.hass.async_create_task(self._salva())

    async def suggerisci(self, cat: str, quanti: int, per_asporto: bool) -> list[dict]:
        sett = self._settimana() or planner.settimana_predefinita(dt_util.now().date())
        try:
            return await gemini.suggerisci(
                async_get_clientsession(self.hass),
                self.opt(CONF_GEMINI_KEY, ""),
                self._modello(),
                cat,
                max(1, min(8, int(quanti))),
                self.settings,
                (sett + timedelta(days=2)).month,
                [c["nome"] for c in self.lib.values()],
                per_asporto,
                self._modello_cambiato,
            )
        except gemini.GeminiError as err:
            raise HomeAssistantError(str(err)) from err

    async def compila(self, nome: str, cat: str | None = None) -> dict:
        nome = (nome or "").strip()
        if not nome:
            raise HomeAssistantError("Scrivi prima il nome del piatto")
        if not self.gemini_attivo:
            raise HomeAssistantError("Serve la chiave di Gemini (Impostazioni → Desco → Configura)")
        try:
            return await gemini.compila_piatto(
                async_get_clientsession(self.hass), self.opt(CONF_GEMINI_KEY, ""), self._modello(),
                nome, cat if cat in ("proteina", "carboidrato", "verdura", "unico") else None,
                self.settings, self._modello_cambiato)
        except gemini.GeminiError as err:
            raise HomeAssistantError(str(err)) from err

    # ------------------------------------------------------------------ lista della spesa

    async def invia_spesa(self) -> dict:
        if not self.data.get("piano"):
            raise HomeAssistantError("Nessun menu: genera prima la settimana")
        entity = self.todo_entity
        if self.hass.states.get(entity) is None:
            raise HomeAssistantError(
                f"La lista {entity} non esiste. Scegline una in Impostazioni → Dispositivi e servizi → "
                "Desco → Configura, oppure aggiungi l'integrazione «Lista della spesa».")
        voci = [v["testo"] for v in planner.lista_spesa(self._pasti(), self.lib, dispensa=self.data["dispensa"])
                if not v["in_casa"]]

        resp = await self.hass.services.async_call(
            "todo", "get_items", {"status": ["needs_action"]},
            target={"entity_id": entity}, blocking=True, return_response=True,
        )
        presenti = {i.get("summary") for i in (resp or {}).get(entity, {}).get("items", [])}

        # toglie le voci inviate la volta precedente e non ancora spuntate
        vecchie = [v for v in self.data.get("spesa_inviata", []) if v in presenti and v not in voci]
        if vecchie:
            try:
                await self.hass.services.async_call(
                    "todo", "remove_item", {"item": vecchie}, target={"entity_id": entity}, blocking=True)
            except Exception as err:  # noqa: BLE001 - la lista potrebbe non supportarlo
                _LOGGER.debug("Rimozione voci precedenti non riuscita: %s", err)

        aggiunte = 0
        for voce in voci:
            if voce in presenti:
                continue
            await self.hass.services.async_call(
                "todo", "add_item", {"item": voce}, target={"entity_id": entity}, blocking=True)
            aggiunte += 1
        self.data["spesa_inviata"] = voci
        if self.data.get("piano"):
            self.data["piano"]["spesa_da_aggiornare"] = False
        await self._salva()
        return {"aggiunte": aggiunte, "rimosse": len(vecchie), "totale": len(voci), "entity": entity}

    async def pulisci_spesa(self) -> int:
        """Nuova settimana: toglie dalla lista le voci messe da Desco la volta prima, spuntate o no.
        Le voci aggiunte a mano restano."""
        inviate = set(self.data.get("spesa_inviata") or [])
        entity = self.todo_entity
        if not inviate or self.hass.states.get(entity) is None:
            return 0
        try:
            resp = await self.hass.services.async_call(
                "todo", "get_items", {"status": ["needs_action", "completed"]},
                target={"entity_id": entity}, blocking=True, return_response=True)
            items = (resp or {}).get(entity, {}).get("items", [])
            da_togliere = [i.get("uid") or i.get("summary") for i in items if i.get("summary") in inviate]
            if da_togliere:
                await self.hass.services.async_call(
                    "todo", "remove_item", {"item": da_togliere}, target={"entity_id": entity}, blocking=True)
        except Exception as err:  # noqa: BLE001 - la lista potrebbe non supportarlo
            _LOGGER.warning("Pulizia della lista della spesa non riuscita: %s", err)
            return 0
        self.data["spesa_inviata"] = []
        await self._salva()
        return len(da_togliere)

    # ------------------------------------------------------------------ menu automatico e approvazione

    async def _notifica(self, titolo: str, testo: str, dati: dict | None = None) -> bool:
        servizi = self.opt(CONF_NOTIFY) or []
        for srv in servizi:
            dominio, _, nome = srv.partition(".")
            if dominio != "notify" or not nome:
                continue
            msg = {"title": titolo, "message": testo}
            if dati and nome not in ("persistent_notification", "send_message"):  # anche ai gruppi (es. notify.famiglia)
                msg["data"] = dati
            try:
                await self.hass.services.async_call("notify", nome, msg, blocking=True)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Notifica Desco a %s non riuscita: %s", srv, err)
        return bool(servizi)

    async def notifica_proposta(self) -> None:
        piano = self.data.get("piano")
        if not piano:
            return
        lun = date.fromisoformat(piano["settimana"])
        fine = lun + timedelta(days=max(p["giorno"] for p in piano["pasti"]))
        await self._notifica(
            f"Menu dal {lun.day:02d}/{lun.month:02d} al {fine.day:02d}/{fine.month:02d} da approvare 🍽️",
            "Tocca per aprire Desco e controllare i pasti.",
            {
                "tag": "desco-menu",
                "alert_once": True,  # il secondo invio sostituisce il primo senza suonare di nuovo
                "priority": "high",  # Android: consegna immediata anche col telefono in riposo
                "ttl": 0,
                "url": "/desco",  # iPhone
                "clickAction": "/desco",  # Android: il tocco apre Desco a schermo intero
            },
        )

    async def menu_automatico(self) -> None:
        """Il giorno e l'ora scelti: prepara il menu della settimana dopo e avvisa la famiglia."""
        st = self.settings
        oggi = dt_util.now().date()
        if not st.get("auto_genera", True) or oggi.weekday() != int(st.get("auto_giorno", 4)):
            return
        prossima = planner.lunedi_di(oggi) + timedelta(days=7)
        piano = self.data.get("piano")
        if not (piano and piano.get("settimana") == prossima.isoformat()):
            await self.genera(prossima.isoformat())
        elif piano.get("stato") == "approvato":
            return  # già fatto e approvato a mano
        await self.notifica_proposta()
        # Il push dell'app mobile può fallire di passaggio (HA lo scrive solo nel log, senza errore
        # per noi): ripetiamo l'invio dopo qualche minuto. Stesso tag + alert_once: se la prima
        # notifica era arrivata, la seconda la aggiorna in silenzio.
        async def _ripeti(_now) -> None:
            p = self.data.get("piano")
            if p and p.get("settimana") == prossima.isoformat() and p.get("stato") != "approvato":
                await self.notifica_proposta()
        for minuti in (3, 15):
            async_call_later(self.hass, minuti * 60, _ripeti)

    # ------------------------------------------------------------------ piatti che volete voi

    async def desiderio(self, azione: str, comp_id: str = "", tipo: str | None = None) -> dict | None:
        """Lista dei piatti da mettere nel prossimo menu. Si svuota da sola quando approvate."""
        lista = self.data["desideri"]
        if azione == "aggiungi":
            if comp_id not in self.lib:
                raise HomeAssistantError("Piatto non trovato nel ricettario")
            lista[:] = [d for d in lista if d["id"] != comp_id]
            lista.append({"id": comp_id, "tipo": tipo if tipo in ("pranzo", "cena") else None})
        elif azione == "togli":
            lista[:] = [d for d in lista if d["id"] != comp_id]
        elif azione == "svuota":
            lista.clear()
        await self._salva()
        return None

    async def inserisci(self, comp_id: str, tipo: str | None = None) -> dict:
        """Mette subito un piatto nel menu attuale, cambiando un solo pasto."""
        piano = self.data.get("piano")
        if not piano:
            raise HomeAssistantError("Nessun menu: genera prima la settimana")
        try:
            pasti, avviso = planner.inserisci_piatto(
                self.lib, self.settings, date.fromisoformat(piano["settimana"]), piano["pasti"],
                comp_id, tipo, self._storico(date.fromisoformat(piano["settimana"])))
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        if pasti != piano["pasti"]:
            self._foto()
            piano["pasti"] = pasti
            await self._salva(piano_cambiato=True)
        dove = next((f"{planner.GIORNI[p['giorno']].lower()} a {p['tipo']}" for p in pasti
                     if comp_id in p.get("componenti", [])), None)
        return {"avviso": avviso, "dove": dove, "nome": self.lib[comp_id]["nome"]}

    async def approva(self, utente: str | None = None) -> dict:
        piano = self.data.get("piano")
        if not piano:
            raise HomeAssistantError("Nessun menu da approvare")
        piano["stato"] = "approvato"
        piano["approvato_da"] = utente
        piano["approvato_il"] = dt_util.now().isoformat()
        # i piatti chiesti che sono entrati nel menu approvato escono dalla lista
        nel_menu = {c for p in piano["pasti"] for c in p.get("componenti", []) if c}
        self.data["desideri"] = [d for d in self.data["desideri"] if d["id"] not in nel_menu]
        r = await self.invia_spesa()
        # la conferma si vede nel pannello (pop-up); niente notifica sul telefono
        return {**r, "utente": utente}

    # ------------------------------------------------------------------ utilità per i sensori

    def oggi(self) -> date:
        return dt_util.now().date()

    @staticmethod
    def ora() -> datetime:
        return dt_util.now()
