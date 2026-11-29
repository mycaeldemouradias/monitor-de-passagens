"""Planejador de viagem: lugares em ordem (país, cidade ou aeroporto) → as combinações de voos mais baratas,
usando só os voos que o monitor já buscou.

- Cada passagem de um lugar para o próximo pode ser um voo monitorado direto ou **dois voos monitorados com
  escala por conta própria** num aeroporto que não está na lista (ex.: REC→SID + SID→LIS). Bilhetes separados:
  a tela sempre avisa do risco.
- Noites em cada lugar são opcionais: em branco, o planejador escolhe os dias mais baratos.
- "Só escala": o lugar entra no caminho sem dormir (conexão de algumas horas, no mesmo aeroporto ou cidade).
"""
from __future__ import annotations

import csv
from collections import defaultdict
from dataclasses import dataclass, field
from functools import lru_cache

from .aeroportos import CSV_PADRAO, chave_cidade, mesma_cidade
from .roteiro import Opcao

CONEXAO_MIN_H = 3      # tempo mínimo entre dois voos no mesmo aeroporto/cidade
TROCA_CIDADE_MIN_H = 12  # chegar numa cidade e sair de outra do mesmo lugar (ex.: LIS → OPO) sem noite marcada
ESCALA_MAX_H = 24      # "só escala" e escala por conta própria: no máximo 1 dia


@dataclass(frozen=True)
class Parada:
    nome: str
    aeroportos: frozenset[str]
    noites_min: int | None = None
    noites_max: int | None = None
    escala: bool = False


@dataclass
class Trecho:
    """Uma passagem entre dois lugares: 1 voo, ou 2 com escala por conta própria."""
    voos: list[Opcao]

    @property
    def partida(self):
        return self.voos[0].partida

    @property
    def chegada(self):
        return self.voos[-1].chegada

    @property
    def preco(self) -> float:
        return sum(o.preco for o in self.voos)

    @property
    def via(self) -> str | None:
        return self.voos[0].destino if len(self.voos) > 1 else None


@dataclass
class Plano:
    trechos: list[Trecho] = field(default_factory=list)

    @property
    def total(self) -> float:
        return sum(t.preco for t in self.trechos)

    @property
    def voos(self) -> list[Opcao]:
        return [o for t in self.trechos for o in t.voos]


@lru_cache(maxsize=2)
def _info() -> dict[str, tuple[str, str, str]]:
    """{código: (cidade, país, continente)} do cadastro de aeroportos."""
    if not CSV_PADRAO.exists():
        return {}
    with open(CSV_PADRAO, newline="", encoding="utf-8") as f:
        return {r["Código IATA"]: (r["Cidade"].split(" (")[0].strip(), r["País"], r.get("Continente", ""))
                for r in csv.DictReader(f) if r.get("Código IATA")}


def _paises() -> dict[str, tuple[str, str]]:
    """{código: (cidade, país)}."""
    return {c: (cid, pais) for c, (cid, pais, _cont) in _info().items()}


#: grupos do filtro do calendário, na ordem da viagem
CATEGORIAS = ["✈️ Ida (Brasil → exterior)", "🏝️ Via Cabo Verde", "🇪🇺 Dentro da Europa", "🏠 Volta (→ Brasil)", "🌐 Outros"]


def categoria_da_viagem(origem: str, destino: str, casa: str = "Brasil") -> str:
    """Em que grupo do filtro a viagem entra, pela geografia dos aeroportos."""
    info = _info()
    _, p_o, c_o = info.get(origem, ("", "", ""))
    _, p_d, c_d = info.get(destino, ("", "", ""))
    if "Cabo Verde" in (p_o, p_d):
        return CATEGORIAS[1]
    if p_o == casa and p_d != casa:
        return CATEGORIAS[0]
    if p_d == casa and p_o != casa:
        return CATEGORIAS[3]
    if c_o == c_d == "Europa":
        return CATEGORIAS[2]
    return CATEGORIAS[4]


def lugares(codigos: set[str]) -> dict[str, frozenset[str]]:
    """Os lugares que dá para escolher, a partir dos aeroportos das viagens: países (todas as portas de
    entrada), cidades e aeroportos. {rótulo: aeroportos}."""
    info = _paises()
    por_pais, por_cidade = defaultdict(set), defaultdict(set)
    for c in codigos:
        cidade, pais = info.get(c, (c, ""))
        if pais:
            por_pais[pais].add(c)
        por_cidade[(chave_cidade(c), cidade)].add(c)
    saida: dict[str, frozenset[str]] = {}
    for pais, cs in sorted(por_pais.items()):
        saida[f"🌍 {pais} ({', '.join(sorted(cs))})"] = frozenset(cs)
    for (_k, cidade), cs in sorted(por_cidade.items(), key=lambda x: x[0][1]):
        if len(cs) > 1:
            saida[f"🏙️ {cidade} ({', '.join(sorted(cs))})"] = frozenset(cs)
    for c in sorted(codigos):
        cidade, pais = info.get(c, (c, ""))
        saida[f"✈️ {c} · {cidade}" + (f" ({pais})" if pais else "")] = frozenset({c})
    return saida


def _horas(a, b) -> float:
    return (b - a).total_seconds() / 3600


def _encaixa_escala(chegou: Opcao, sai: Opcao) -> bool:
    """Conexão por conta própria: mesmo aeroporto (ou cidade), de CONEXAO_MIN_H a ESCALA_MAX_H."""
    return mesma_cidade(chegou.destino, sai.origem) and CONEXAO_MIN_H <= _horas(chegou.chegada, sai.partida) <= ESCALA_MAX_H


def opcoes_de_trecho(voos_por_par: dict[tuple[str, str], list[Opcao]], de: frozenset[str],
                     para: frozenset[str], com_escala: bool = True) -> list[Trecho]:
    """Voos diretos de `de` para `para` e, se `com_escala`, pares A→X + X→B monitorados (X fora dos dois)."""
    saida = [Trecho([o]) for (a, b), lista in voos_por_par.items() if a in de and b in para for o in lista]
    if com_escala:
        meio = {b for (a, b) in voos_por_par if a in de and b not in de and b not in para}
        for x in meio:
            ida = [o for (a, b), lista in voos_por_par.items() if a in de and b == x for o in lista]
            volta = [o for (a, b), lista in voos_por_par.items() if mesma_cidade(a, x) and b in para for o in lista]
            for o1 in ida:
                for o2 in volta:
                    if _encaixa_escala(o1, o2):
                        saida.append(Trecho([o1, o2]))
    return saida


def _encaixa_parada(chegou: Trecho, sai: Trecho, parada: Parada) -> bool:
    """O próximo trecho pode sair depois de ficar nesta parada?"""
    a, b = chegou.chegada, sai.partida
    if parada.escala:
        return mesma_cidade(chegou.voos[-1].destino, sai.voos[0].origem) and \
            CONEXAO_MIN_H <= _horas(a, b) <= ESCALA_MAX_H
    if parada.noites_min is None and parada.noites_max is None:
        minimo = CONEXAO_MIN_H if mesma_cidade(chegou.voos[-1].destino, sai.voos[0].origem) else TROCA_CIDADE_MIN_H
        return _horas(a, b) >= minimo
    noites = (b.date() - a.date()).days
    if parada.noites_min is not None and noites < parada.noites_min:
        return False
    if parada.noites_max is not None and noites > parada.noites_max:
        return False
    return _horas(a, b) >= CONEXAO_MIN_H


def planejar(paradas: list[Parada], voos: dict, limite: int = 5, com_escala: bool = True,
             por_dia: int = 12) -> list[Plano]:
    """As `limite` combinações mais baratas que passam pelos lugares na ordem pedida.

    `voos`: {viagem: {data: [Opcao]}} (os voos guardados). Só entram voos só de ida, com horário.
    Para não explodir, guarda os `por_dia` caminhos mais baratos que chegam em cada dia, a cada passo.
    """
    if len(paradas) < 2:
        return []
    por_par: dict[tuple[str, str], list[Opcao]] = defaultdict(list)
    for dias in voos.values():
        for lista in dias.values():
            for o in lista:
                if o.volta is None and o.partida and o.chegada:
                    por_par[(o.origem, o.destino)].append(o)
    caminhos: list[Plano] = [Plano([t]) for t in opcoes_de_trecho(por_par, paradas[0].aeroportos,
                                                                   paradas[1].aeroportos, com_escala)]
    for i in range(1, len(paradas) - 1):
        caminhos = _podar(caminhos, por_dia)
        proximos = opcoes_de_trecho(por_par, paradas[i].aeroportos, paradas[i + 1].aeroportos, com_escala)
        caminhos = [Plano(p.trechos + [t]) for p in caminhos for t in proximos
                    if _encaixa_parada(p.trechos[-1], t, paradas[i])]
    unicos, vistos = [], set()
    for p in sorted(caminhos, key=lambda p: p.total):
        chave = tuple((o.rota_id, o.partida) for o in p.voos)
        if chave not in vistos:
            vistos.add(chave)
            unicos.append(p)
        if len(unicos) == limite:
            break
    return unicos


def _podar(caminhos: list[Plano], por_dia: int) -> list[Plano]:
    por_chegada: dict = defaultdict(list)
    for p in sorted(caminhos, key=lambda p: p.total):
        lista = por_chegada[(p.trechos[-1].chegada.date(), p.trechos[-1].voos[-1].destino)]
        if len(lista) < por_dia:
            lista.append(p)
    return [p for lista in por_chegada.values() for p in lista]


def escalas_por_conta(plano: Plano) -> list[str]:
    """Aeroportos onde o plano tem escala por conta própria (bilhetes separados)."""
    return [t.via for t in plano.trechos if t.via]


__all__ = ["Parada", "Plano", "Trecho", "lugares", "planejar", "opcoes_de_trecho", "escalas_por_conta",
           "CONEXAO_MIN_H", "ESCALA_MAX_H"]
