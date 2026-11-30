"""Resumo diário no Telegram: o melhor preço da rodada mais recente e o menor já registrado.

Sai uma vez por dia, na primeira rodada a partir de `resumo_diario_hora` (hora de Recife). Durante o
dia, os avisos só saem quando o preço bate uma das regras (preço-alvo, menor já visto ou queda de X%).
"""
from __future__ import annotations

import csv
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import Geral, consultas_da_rota
from .historico import Estado
from .models import Rota
from .regras import brl
from .roteiro import combinar, conflito, ler_voos, opcoes, sem_passado, todos_os_voos

FUSO = ZoneInfo("America/Recife")


def deve_mandar_resumo(estado: Estado, geral: Geral, agora: datetime) -> bool:
    if geral.resumo_diario_hora is None:
        return False
    local = agora.astimezone(FUSO)
    return local.hour >= geral.resumo_diario_hora and estado.dados.get("ultimo_resumo") != local.date().isoformat()


def marcar_resumo(estado: Estado, agora: datetime) -> None:
    estado.dados["ultimo_resumo"] = agora.astimezone(FUSO).date().isoformat()


def _datas(linha: dict) -> str:
    ida = date.fromisoformat(linha["ida"]).strftime("%d/%m")
    return ida + (f" → {date.fromisoformat(linha['volta']):%d/%m}" if linha.get("volta") else " (só ida)")


def _aviso_fora_da_curva(menor: dict, mesma_busca: list[dict]) -> str:
    """Marca (não esconde) um menor preço que apareceu uma vez só e ficou abaixo da metade do normal para
    aquela mesma data: pode ter sido erro da fonte (ex.: opo-gig R$ 522 em 22/11, com a API antiga)."""
    precos = sorted(l["_preco"] for l in mesma_busca)
    if len(precos) < 5:
        return ""
    mediana = precos[len(precos) // 2]
    parecidos = sum(1 for p in precos if p <= menor["_preco"] * 1.1)
    if menor["_preco"] < mediana * 0.5 and parecidos == 1:
        return (f"\n   ⚠️ leitura isolada, bem abaixo das outras dessa data (normal ~{brl(mediana)}): "
                "pode ter sido erro da fonte")
    return ""


def montar_resumo(arq_csv: Path, rotas: list[Rota], agora: datetime, todas: list[Rota] | None = None,
                  arq_voos: Path | None = None) -> str:
    linhas = []
    if arq_csv.exists():
        with open(arq_csv, newline="", encoding="utf-8") as f:
            for l in csv.DictReader(f):
                try:
                    l["_ts"], l["_preco"] = datetime.fromisoformat(l["data_hora_utc"]), float(l["preco"])
                except (KeyError, ValueError):
                    continue
                linhas.append(l)
    por_id = {r.id: r for r in (todas or rotas)}
    voos = sem_passado(todos_os_voos(opcoes(linhas), ler_voos(arq_voos) if arq_voos else {}), agora) \
        if any(r.depois_de for r in rotas) else {}
    nomes = {r.id: r.nome or r.id for r in por_id.values()}
    rodada = agora.astimezone(FUSO)
    partes = [f"☀️ Resumo das passagens — {rodada:%d/%m}",
              f"💰 agora = melhor preço da última rodada ({rodada:%H:%M} Recife) · "
              "📉 menor = o menor já registrado para as mesmas datas"]
    for rota in rotas:
        da_rota = [l for l in linhas if l.get("rota_id") == rota.id]
        atuais = [l for l in da_rota if l["_ts"] == agora]
        pessoas = f" · {rota.adultos} pessoa{'s' if rota.adultos > 1 else ''}"
        titulo = f"\n✈️ {rota.nome or rota.id} — {rota.origem} → {rota.destino}{pessoas}"
        if not atuais:
            partes.append(f"{titulo}\nsem preço retornado nesta rodada")
            continue
        # Uma rota pode pesquisar várias datas. Primeiro usamos apenas as ofertas
        # consolidadas nesta execução e então mostramos a melhor data/preço atual.
        m = min(atuais, key=lambda l: l["_preco"])
        onde = m["fonte"] + (f" ({m['vendedor']})" if m.get("vendedor") else "")
        texto = f"{titulo}\n💰 agora: {brl(m['_preco'])} · {_datas(m)} · {onde}"
        # o menor já registrado, só nas buscas que a viagem faz hoje (datas que já passaram ou de uma
        # configuração antiga, como outra data ou nº de adultos, ficam de fora)
        try:
            chaves = {c.chave for c in consultas_da_rota(rota, "BRL", rodada.date())}
        except Exception:  # noqa: BLE001 — sem a lista de buscas, compara com tudo da viagem
            chaves = {l.get("chave") for l in da_rota}
        menor = min((l for l in da_rota if l.get("chave") in chaves), key=lambda l: l["_preco"], default=m)
        if menor["_preco"] < m["_preco"] - 0.005:
            texto += (f"\n📉 menor: {brl(menor['_preco'])} · {_datas(menor)} · "
                      f"visto em {menor['_ts'].astimezone(FUSO):%d/%m %H:%M}")
            texto += _aviso_fora_da_curva(menor, [l for l in da_rota if l.get("chave") == menor.get("chave")])
        else:
            texto += "\n📉 menor: é o preço de agora (o menor já registrado)"
        if rota.preco_alvo:
            texto += f"\n   seu aviso: abaixo de {brl(rota.preco_alvo)}"
        anteriores = [a for a in rota.depois_de if a in por_id]
        if anteriores:
            esta = next((o for o in voos.get(rota.id, {}).get(date.fromisoformat(m["ida"]), [])
                         if abs(o.preco - m["_preco"]) < 0.01), None)
            aviso = conflito({a: voos.get(a, {}) for a in anteriores}, esta, rota.intervalo_min_horas,
                             rota.intervalo_max_horas, nomes) if esta else ""
            if aviso:
                texto += f"\n   ⚠️ o mais barato {aviso}"
            usaveis = lambda r: [o for d in voos.get(r, {}).values() for o in d if o.partida and o.chegada]
            pares = [c for a in anteriores for c in combinar([usaveis(a), usaveis(rota.id)],
                                                            [(rota.intervalo_min_horas, rota.intervalo_max_horas)], 1)]
            if pares:
                p = min(pares, key=lambda c: c.total)
                a, b = p.trechos
                texto += (f"\n   🔗 encaixe mais barato: {nomes.get(a.rota_id)} {a.data:%d/%m} + esta "
                          f"{b.data:%d/%m} = {brl(p.total)}")
            else:
                texto += f"\n   🔗 nenhuma data encaixa depois de {' ou '.join(nomes.get(a, a) for a in anteriores)}"
        partes.append(texto)
    partes.append("\nDurante o dia, só aviso quando o preço bater uma das suas regras.")
    return "\n".join(partes)
