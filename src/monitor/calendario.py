"""Calendário de voos em HTML: usado pelo painel (Streamlit) e pela página com senha (monitor.pagina)."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta

from .aeroportos import todos as aeroportos
from .models import DIAS
from .regras import brl
from .roteiro import Cenario, conflito


MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
         "novembro", "dezembro"]
CORES_CIDADES = ["#dbeafe", "#fde68a", "#ddd6fe", "#fbcfe8", "#bbf7d0", "#fed7aa", "#cffafe", "#e5e7eb"]
#: tema escuro (painel): a cidade vira uma faixa fina no topo do dia, com a cor forte correspondente
CORES_CIDADES_FORTES = ["#3b82f6", "#eab308", "#a855f7", "#ec4899", "#22c55e", "#f97316", "#06b6d4", "#9ca3af"]


def cidade_curta(codigo: str) -> str:
    nome = aeroportos().get(codigo, codigo)
    return nome.split(" – ")[0].split(" · ")[0]


def _quando(dt: datetime) -> str:
    return f"{DIAS[dt.weekday()]} {dt:%d/%m %H:%M}"


#: escala do "Mapa de preços", do mais barato ao mais caro (o vermelho fica reservado para problemas)
CORES_PRECO = ["#bbf7d0", "#d9f99d", "#fde68a", "#fdba74"]
CORES_PRECO_ESCURO = ["#166534", "#4d7c0f", "#a16207", "#b45309"]


def menores_do_dia(op: dict, sel: list[str], somente: set | None = None) -> dict:
    """{dia: o voo mais barato do dia} entre as viagens escolhidas."""
    saida: dict = {}
    for r in sel:
        for dia, o in op.get(r, {}).items():
            if somente is not None and (r, dia) not in somente:
                continue
            if dia not in saida or o.preco < saida[dia].preco:
                saida[dia] = o
    return saida


def faixas_de_preco(precos: list[float], n: int = len(CORES_PRECO)) -> list[tuple[float, float]]:
    """Até `n` faixas de preço (quantis) para colorir o mapa: [(de, até), ...], do mais barato ao mais caro."""
    v = sorted(p for p in precos if p is not None)
    if not v:
        return []
    cortes = sorted({v[0], v[-1], *(v[min(len(v) - 1, round(len(v) * i / n))] for i in range(1, n))})
    if len(cortes) == 1:
        return [(cortes[0], cortes[0])]
    return list(zip(cortes, cortes[1:]))


def faixa_do_preco(preco: float, faixas: list[tuple[float, float]]) -> int:
    """Índice da faixa do preço (0 = mais barato)."""
    for i, (_de, ate) in enumerate(faixas):
        if preco <= ate:
            return i
    return max(len(faixas) - 1, 0)


def cor_da_faixa(i: int, n: int, escuro: bool = False) -> str:
    """Cor da faixa i de n, espalhada pela escala inteira (a mais cara é sempre a última cor)."""
    cores = CORES_PRECO_ESCURO if escuro else CORES_PRECO
    if n <= 1:
        return cores[0]
    return cores[round(i * (len(cores) - 1) / (n - 1))]


def escalas_curtas(texto: str) -> str:
    """"1 escala(s) sem aeroporto/tempo informado" → "1 escala"; "MXP 115min" → "1 escala"; "" → "direto"."""
    import re
    if not texto:
        return "direto"
    m = re.match(r"(\d+) escala", texto)
    n = int(m[1]) if m else len([p for p in texto.split(";") if p.strip()])
    return "direto" if n == 0 else f"{n} escala{'s' if n > 1 else ''}"


def ha_quanto(horas: float) -> str:
    """Idade de um preço: "há 20 min", "há 3 h", "há 2 dias"."""
    if horas < 1:
        return f"há {max(int(horas * 60), 1)} min"
    if horas < 48:
        return f"há {int(horas)} h"
    return f"há {int(horas // 24)} dias"


def horas_desde(coleta, agora: datetime) -> float | None:
    if coleta is None:
        return None
    if coleta.tzinfo is None and agora.tzinfo is not None:
        agora = agora.replace(tzinfo=None)
    elif coleta.tzinfo is not None and agora.tzinfo is None:
        coleta = coleta.replace(tzinfo=None)
    return max((agora - coleta).total_seconds() / 3600, 0.0)


def resumo_do_historico(leituras: list[tuple[datetime, float]], atual: float, dias_media: int = 7) -> dict:
    """Do histórico de UMA busca (mesmo trecho e data): menor já visto, média recente, nº de leituras e o selo
    ("menor já visto" ou "↓ X% vs. média"). Sem selo com menos de 3 leituras."""
    if not leituras:
        return {"n": 0}
    leituras = sorted(leituras)
    minimo_quando, minimo = min(leituras, key=lambda x: x[1])
    limite = leituras[-1][0] - timedelta(days=dias_media)
    recentes = [p for q, p in leituras if q >= limite]
    media = sum(recentes) / len(recentes)
    selo = ""
    if len(leituras) >= 3:
        if atual <= minimo + 0.005:
            selo = "menor já visto"
        elif atual < media * 0.95:
            selo = f"↓ {round((1 - atual / media) * 100)}% vs. média"
    return {"n": len(leituras), "desde": leituras[0][0], "minimo": minimo, "minimo_quando": minimo_quando,
            "media": media, "dias_media": dias_media, "selo": selo}


def locais_do_roteiro(cen) -> tuple[dict, list[str]]:
    """({dia: onde a pessoa está}, cidades na ordem da viagem). Vazio sem roteiro."""
    local: dict[date, str] = {}
    if not cen:
        return local, []
    t = cen.trechos
    for dest, de, ate in cen.estadias():
        d = de.date()
        while d <= ate.date():
            local[d] = cidade_curta(dest)
            d += timedelta(days=1)
    local.setdefault(t[0].partida.date(), cidade_curta(t[0].origem))
    local.setdefault(t[-1].chegada.date(), cidade_curta(t[-1].destino))
    cidades = list(dict.fromkeys(local.values()))
    for o in t:  # dias de voo: "Tampa → Minneapolis"; dentro de um voo longo: "em trânsito"
        d = o.partida.date()
        while d <= o.chegada.date():
            if d == o.partida.date():
                local[d] = f"{cidade_curta(o.origem)} → {cidade_curta(o.destino)}"
            elif d < o.chegada.date():
                local[d] = "✈️ em trânsito"
            elif d not in local or local[d] == "✈️ em trânsito":
                local[d] = cidade_curta(o.destino)
            d += timedelta(days=1)
    return local, cidades


def cores_das_cidades(cidades: list[str], escuro: bool = False) -> dict[str, str]:
    paleta = CORES_CIDADES_FORTES if escuro else CORES_CIDADES
    return {c: paleta[i % len(paleta)] for i, c in enumerate(cidades)}


def _mais_baratos_do_dia(chips: list) -> dict:
    """Para cada voo do dia: motivo de ser o mais barato entre os do mesmo destino ou da mesma origem."""
    from .aeroportos import chave_cidade
    motivos: dict = defaultdict(list)
    for campo, texto in (("destino", "para {}"), ("origem", "saindo de {}")):
        grupos: dict = defaultdict(list)
        for o in chips:
            grupos[chave_cidade(getattr(o, campo))].append(o)
        for lista in grupos.values():
            if len(lista) >= 2:  # só faz sentido comparar quando há mais de uma rota
                m = min(lista, key=lambda o: o.preco)
                motivos[id(m)].append(texto.format(cidade_curta(getattr(m, campo))))
    return motivos


def calendario_html(ano: int, mes: int, op: dict, sel: list[str], cen: Cenario | None, nomes: dict,
                    voos: dict | None = None, rotas_lig: dict | None = None, clicavel: bool = False,
                    problemas: dict | None = None, noites: dict | None = None,
                    adultos: dict | None = None, somente: set | None = None, noites_editaveis: bool = True,
                    modo: str = "detalhado", max_por_dia: int | None = None, faixas: list | None = None,
                    tema: str = "claro", agora: datetime | None = None, noites_resumo: dict | None = None) -> str:
    """`somente`: {(viagem, data)} — "visão limpa", mostra só esses voos (ex.: os do roteiro escolhido)."""
    import calendar
    import html

    # onde a pessoa está em cada dia (só quando há um roteiro escolhido)
    escuro = tema == "escuro"
    local, cidades = locais_do_roteiro(cen)
    no_roteiro: set = {(o.rota_id, o.data) for o in cen.trechos} if cen else set()
    cores = cores_das_cidades(cidades, escuro)
    for nome in list(local.values()):
        if "→" in nome:
            cores.setdefault(nome, cores.get(nome.split(" → ")[1], "#e0e7ff"))
    cores["✈️ em trânsito"] = "#6366f1" if escuro else "#e0e7ff"
    voo_do_roteiro = {(o.rota_id, o.data): o for o in (cen.trechos if cen else [])}

    # "todos os voos": a cor de cada voo compara o trecho com ele mesmo nos outros dias
    faixas_rota = {r: faixas_de_preco([o.preco for o in op.get(r, {}).values()]) for r in sel} if modo == "todos" else {}
    linhas = ['<table class="cal"><tr>' + "".join(f"<th>{d}</th>" for d in DIAS) + "</tr>"]
    for semana in calendar.Calendar(firstweekday=0).monthdatescalendar(ano, mes):
        linhas.append("<tr>")
        for dia in semana:
            fora = dia.month != mes
            fundo = cores.get(local.get(dia, ""), "")
            estilo = f' style="background:{fundo};color:#111827"' if fundo and not fora and not escuro else ""
            abre = f' data-dia="{dia.isoformat()}" title="Ver todos os voos e horários do dia"' \
                if clicavel and modo == "todos" and not fora else ""
            cel = [f'<div class="cid" style="background:{fundo}"></div>'] if escuro and fundo and not fora else []
            cel.append(f'<div class="num"{abre}>{dia.day}</div>')
            if not fora and dia in local:
                marca = "" if local[dia].startswith("✈️") else "📍 "
                cel.append(f'<div class="loc">{marca}{html.escape(local[dia])}</div>')
            chips = [] if fora else [o for r in sel if (o := op.get(r, {}).get(dia))
                                     and (somente is None or (r, dia) in somente)]
            if modo == "mapa":
                if chips:
                    cel.append(_celula_mapa(dia, chips, no_roteiro, faixas or [], escuro, agora))
                if not fora and noites_resumo and dia in noites_resumo:
                    cel.append(_marca_noite(*noites_resumo[dia]))
                if not fora and noites and dia in noites:
                    cel.append(_faixa_noite(dia, noites[dia], clicavel and noites_editaveis))
                linhas.append(f'<td class="{"fora" if fora else ""}"{estilo}>{"".join(cel)}</td>')
                continue
            baratos = _mais_baratos_do_dia(chips)
            ordem = sorted(chips, key=lambda o: o.preco)
            escondidos = 0
            if max_por_dia and len(ordem) > max_por_dia:
                # os voos do roteiro e os com problema sempre aparecem; o resto, os mais baratos
                fixos = [o for o in ordem if (o.rota_id, dia) in no_roteiro or (problemas or {}).get((o.rota_id, dia))]
                outros = [o for o in ordem if o not in fixos][:max(max_por_dia - len(fixos), 0)]
                visiveis = sorted(fixos + outros, key=lambda o: o.preco)
                escondidos = len(ordem) - len(visiveis)
                ordem = visiveis
            for o in ordem:
                r = o.rota_id
                no_rot = (r, dia) in no_roteiro
                if no_rot:  # o voo do roteiro pode não ser o mais barato do dia: mostra o escolhido
                    o = voo_do_roteiro[(r, dia)]
                classes = "chip" + (" barato" if id(o) in baratos or baratos.get(id(op[r][dia])) else "")
                classes += " voo" if no_rot else ""
                titulo = f"{nomes.get(r, r)} · {o.fonte}" + (f" · {o.vendedor}" if o.vendedor else "")
                motivo = baratos.get(id(op[r][dia]))
                if motivo:
                    titulo += " · mais barato do dia " + " e ".join(motivo)
                lig = (rotas_lig or {}).get(r)
                aviso = conflito({a: (voos or {}).get(a, {}) for a in lig.depois_de}, o, lig.intervalo_min_horas,
                                 lig.intervalo_max_horas, nomes) if lig and lig.depois_de and not no_rot else ""
                icone = "✈️ " if no_rot else ("★ " if motivo else "")
                if aviso:
                    classes += " conflito"
                    icone = "⚠️ " + icone
                    titulo += " · ⚠️ o mais barato " + aviso
                h_idade = horas_desde(o.coleta, agora) if agora else None
                if h_idade is not None:  # painel: idade do preço; mais de 24 h fica esmaecido
                    titulo += f" · buscado {ha_quanto(h_idade)}"
                    if h_idade > 24:
                        classes += " velho"
                hora = ""
                if o.partida and o.chegada:
                    dias = (o.chegada.date() - o.partida.date()).days
                    hora = (f'<span class="hora">sai {o.partida:%H:%M} · chega {o.chegada:%H:%M}'
                            + (f" ({o.chegada:%d/%m})" if dias else "") + "</span>")
                problema = (problemas or {}).get((r, dia))
                if problema:  # voo marcado: ❌ choque de horário / ⚠️ fora das ligações
                    tipo, motivo = problema
                    classes += " problema" if tipo == "sobrepoe" else " foraregra"
                    icone = "❌ " if tipo == "sobrepoe" else "⚠️ "
                    titulo = html.escape(motivo) + " · " + titulo
                marca_id = ""
                if clicavel:  # dados para a página com senha somar o total (por pessoa) e achar choques no navegador
                    marca_id = (f' data-id="{html.escape(r)}|{dia.isoformat()}" data-preco="{o.preco / max((adultos or {}).get(r, 1), 1):.2f}"'
                                + (f' data-partida="{o.partida:%Y-%m-%dT%H:%M}" data-chegada="{o.chegada:%Y-%m-%dT%H:%M}"'
                                   if o.partida and o.chegada else ""))
                if modo == "todos":  # uma linha por voo; horário, escalas e preço exato no "passar o mouse"
                    fx = faixas_rota.get(r) or []
                    cor = cor_da_faixa(faixa_do_preco(o.preco, fx), len(fx), escuro) if len(fx) > 1 else ""
                    pinta = f' style="background:{cor}"' if cor and not (no_rot or problema) else ""
                    if o.partida and o.chegada:
                        dias = (o.chegada.date() - o.partida.date()).days
                        titulo += f" · sai {o.partida:%H:%M} → chega {o.chegada:%H:%M}" + (f" (+{dias})" if dias else "")
                    titulo += f" · {brl(o.preco)}" + (f" · {o.escalas}" if o.escalas else "")
                    curto = f"{round(o.preco):,}".replace(",", ".")  # em R$, sem centavos (o exato fica no título)
                    sinal = icone if problema or aviso else ""             # ✈️ e ★ ficam por conta das cores
                    cel.append(f'<div class="{classes.replace(" barato", "")} mini"{marca_id}{pinta} '
                               f'title="{html.escape(titulo)}"><span class="tr">{sinal}{o.origem}→{o.destino}</span>'
                               f'<b>{curto}</b></div>')
                    continue
                if escuro:  # cartão em 2 linhas: "REC→LIS · R$ 2.445" / "10:00 → 07:20 +1 · 1 escala · cia"
                    linha2 = ""
                    if o.partida and o.chegada:
                        dias = (o.chegada.date() - o.partida.date()).days
                        linha2 = f"{o.partida:%H:%M} → {o.chegada:%H:%M}" + (f" +{dias}" if dias else "") + " · "
                    linha2 += escalas_curtas(o.escalas) + (f" · {o.companhia}" if getattr(o, "companhia", "") else "")
                    cel.append(f'<div class="{classes}"{marca_id} title="{html.escape(titulo)}">{icone}{o.origem}→{o.destino} · '
                               f'<b class="rs">{html.escape(brl(o.preco))}</b><span class="linha2">{html.escape(linha2)}</span></div>')
                    continue
                cel.append(f'<div class="{classes}"{marca_id} title="{html.escape(titulo)}">{icone}{o.origem}→{o.destino} '
                           f'<b>{html.escape(brl(o.preco))}</b>{hora}</div>')
            if escondidos:
                cel.append(f'<div class="mais" data-dia="{dia.isoformat()}">+{escondidos} voo{"s" if escondidos > 1 else ""}</div>')
            if not fora and noites_resumo and dia in noites_resumo:
                cel.append(_marca_noite(*noites_resumo[dia]))
            if not fora and noites and dia in noites:
                cel.append(_faixa_noite(dia, noites[dia], clicavel and noites_editaveis))
            linhas.append(f'<td class="{"fora" if fora else ""}"{estilo}>{"".join(cel)}</td>')
        linhas.append("</tr>")
    linhas.append("</table>")
    css = """<style>
    table.cal{width:100%;border-collapse:collapse;table-layout:fixed;font-size:12px;background:#ffffff;color:#111827}
    table.cal th{padding:6px;text-align:left;color:#111827;background:#f3f4f6;border-bottom:2px solid #d1d5db}
    table.cal td{vertical-align:top;height:92px;padding:4px;border:1px solid #d1d5db;color:#111827;background:#ffffff}
    table.cal td.fora{background:#f3f4f6;color:#9ca3af}
    .cal .num{font-weight:600;margin-bottom:2px}
    .cal .loc{font-size:11px;font-weight:600;margin-bottom:2px}
    .cal .hora{font-size:10.5px;opacity:.85;display:block}
    .cal .chip{color:#111827;background:#f3f4f6;border-radius:6px;padding:2px 4px;margin:2px 0;line-height:1.25;overflow-wrap:anywhere}
    .cal .chip.barato{background:#dcfce7;border:1px solid #16a34a}
    .cal .chip.voo{background:#1d4ed8;color:#fff;border:none}
    .cal .chip.conflito{border:1px dashed #dc2626}
    .cal .chip.problema{background:#dc2626 !important;color:#fff !important;border:none !important}
    .cal .chip.foraregra{background:#f59e0b !important;color:#111827 !important;border:none !important}
    .cal .num[data-dia]{cursor:pointer;display:inline-block;padding:0 4px;border-radius:4px}
    .cal .num[data-dia]:hover{background:#1d4ed8;color:#fff}
    .cal .velho{opacity:.45}
    .cal .nr{font-size:10px;margin-top:3px;padding:1px 4px;border-radius:4px;border-left:3px solid #9ca3af;
      background:rgba(156,163,175,.15);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
    .cal .nr.ok{border-left-color:#22c55e}
    .cal .nr.busca{border-left-color:#f59e0b}
    .cal .nr.aviso{border-left-color:#f97316}
    .cal .chip.mini{display:flex;justify-content:space-between;gap:3px;padding:1px 3px;margin:1px 0;font-size:var(--mini,10px);
      line-height:1.4;white-space:nowrap;overflow:hidden}
    .cal .chip.mini .tr{overflow:hidden;text-overflow:ellipsis;letter-spacing:-.2px}
    .cal .mapa{border-radius:8px;padding:6px 6px 5px;cursor:pointer;color:#111827;line-height:1.3}
    .cal .mapa:hover,.cal .mais:hover{outline:2px solid #60a5fa}
    .cal .mapa .p{font-size:15px;font-weight:700;white-space:nowrap}
    .cal .mapa .t{font-size:11px}
    .cal .mapa .q{font-size:10.5px;opacity:.8}
    .cal .mapa .rt{font-size:10.5px;font-weight:600;color:#1d4ed8}
    .cal .mais{font-size:11px;font-weight:600;color:#1d4ed8;cursor:pointer;padding:2px 4px}
    .cal .noite{margin-top:5px;border-top:1px dashed #6b7280;padding-top:3px;font-size:11px;line-height:1.3}
    .cal .noite .nt{display:block;opacity:.85}
    .cal .noite.paga .nt b{color:#9a3412}
    .cal .noite select{font-size:11px;max-width:100%;padding:1px 2px;border:1px solid #9ca3af;border-radius:4px;background:#fff;color:#111827}
    .cal .noite a{color:#1d4ed8}
    </style>"""
    if escuro:
        css += CSS_ESCURO
    return css + "".join(linhas)


CSS_ESCURO = """<style>
    table.cal{background:#0e1117;color:#e5e7eb}
    table.cal th{color:#cbd5e1;background:#1f2937;border-bottom:2px solid #374151}
    table.cal td{border:1px solid #2b3442;color:#e5e7eb;background:#111827}
    table.cal td.fora{background:#0b0f17;color:#4b5563}
    .cal .chip{color:#e5e7eb;background:#1f2937}
    .cal .chip.barato{background:#14532d;border:1px solid #22c55e}
    .cal .chip.voo{background:#2563eb;color:#fff}
    .cal .chip.conflito{border:1px dashed #f87171}
    .cal .rs{white-space:nowrap}
    .cal .linha2{display:block;font-size:10.5px;opacity:.8;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
    .cal .cid{height:4px;border-radius:2px;margin:-1px -1px 3px}
    .cal .mapa{color:#f9fafb}
    .cal .mapa .rt,.cal .mais{color:#93c5fd}
    .cal .noite{border-top:1px dashed #4b5563}
    .cal .noite select{background:#1f2937;color:#e5e7eb;border-color:#4b5563}
    .cal .noite a{color:#93c5fd}
    .cal .noite.paga .nt b{color:#fdba74}
    </style>"""


def _celula_mapa(dia: date, chips: list, no_roteiro: set, faixas: list, escuro: bool = False,
                 agora: datetime | None = None) -> str:
    """Mapa de preços: só o menor preço do dia e a rota, com a cor da faixa. Clicar abre os voos do dia."""
    import html
    o = min(chips, key=lambda o: o.preco)
    cor = cor_da_faixa(faixa_do_preco(o.preco, faixas), len(faixas), escuro) if faixas else ("#1f2937" if escuro else "#f3f4f6")
    no_rot = [c for c in chips if (c.rota_id, dia) in no_roteiro]
    extra = f'<div class="rt">✈️ no roteiro: {html.escape(no_rot[0].origem)}→{html.escape(no_rot[0].destino)}</div>' if no_rot else ""
    outros = f"+{len(chips) - 1} trecho{'s' if len(chips) > 2 else ''}" if len(chips) > 1 else "1 trecho"
    h = horas_desde(o.coleta, agora) if agora else None
    velho = " velho" if h is not None and h > 24 else ""
    titulo = "Ver todos os voos do dia" + (f" · menor preço buscado {ha_quanto(h)}" if h is not None else "")
    return (f'<div class="mapa{velho}" data-dia="{dia.isoformat()}" style="background:{cor}" title="{titulo}">'
            f'<div class="p">{html.escape(brl(o.preco))}</div><div class="t">{html.escape(o.origem)}→{html.escape(o.destino)}</div>'
            f'<div class="q">{outros}</div>{extra}</div>')


def _marca_noite(texto: str, classe: str) -> str:
    import html
    return f'<div class="nr {classe}" title="{html.escape(texto)}">{html.escape(texto)}</div>'


def _faixa_noite(dia: date, n: dict, editavel: bool) -> str:
    """🌙 onde você dorme na noite que começa neste dia (escolha + preço da reserva)."""
    import html
    if n["tipo"] == "aviao" or not editavel:
        rotulo = html.escape(n["rotulo"])
    else:
        opts = "".join(f'<option value="{html.escape(v)}"{" selected" if v == n["tipo"] else ""}>{html.escape(r)}</option>'
                       for v, r in n["opcoes"])
        rotulo = f'<select data-noite="{dia.isoformat()}">{opts}</select>'
    classe = "noite paga" if n["tipo"].startswith("g:") else "noite"
    return f'<div class="{classe}">🌙 {rotulo}<span class="nt">{n.get("texto", "")}</span></div>'


def resumo_das_noites(ns: list, cs: list, cfg) -> dict:
    """{dia: (texto curto, classe)} da hospedagem de cada noite, para marcar no calendário de viagem.
    classe: ok (com preço) · busca (a buscar) · aviso (sem hospedagem / nenhum link serve) · neutro."""
    nomes = dict(cfg.opcoes())
    por_dia: dict = {}
    for c in cs:
        d = c.reserva.entrada
        while d < c.reserva.saida:
            por_dia[d] = c
            d += timedelta(days=1)
    saida = {}
    for n in ns:
        if n.tipo == "aviao":
            saida[n.data] = ("✈️ noite no avião", "neutro")
        elif n.tipo == "casa":
            saida[n.data] = ("👪 casa de família", "neutro")
        elif n.tipo == "sem":
            saida[n.data] = ("🧳 sem hospedagem", "aviso")
        else:
            nome = nomes.get(n.tipo, n.tipo).replace("🏠 ", "")
            c = por_dia.get(n.data)
            if c and c.total is not None:
                saida[n.data] = (f"🏨 {nome} · {brl(c.total)}" if n.data == c.reserva.entrada else f"🏨 {nome}", "ok")
            elif c and c.situacao == "indisponivel":
                saida[n.data] = (f"⚠️ {nome}: nenhum link serve", "aviso")
            else:
                saida[n.data] = (f"🏨 {nome} · a buscar", "busca")
    return saida


def noites_do_calendario(ns: list, cs: list, cfg) -> dict:
    """{dia: {tipo, rotulo, opcoes, texto}} para desenhar as noites do roteiro no calendário."""
    import html
    opcoes = cfg.opcoes()
    nomes = dict(opcoes) | {"aviao": "✈️ No avião"}
    por_dia: dict = {}
    for c in cs:
        r = c.reserva
        d = r.entrada
        while d < r.saida:
            por_dia[d] = c
            d += timedelta(days=1)
    saida = {}
    for n in ns:
        texto = ""
        c = por_dia.get(n.data)
        if c:
            if n.data == c.reserva.entrada:
                periodo = f"{c.reserva.noites} noite(s), {c.reserva.entrada:%d/%m}→{c.reserva.saida:%d/%m}"
                if c.total is not None:
                    link = f' · <a href="{html.escape(c.link)}" target="_blank" rel="noopener">abrir</a>' if c.link else ""
                    texto = f"<b>{html.escape(brl(c.total))}</b> · {periodo} · {html.escape(c.nome[:28])}{link}"
                    if c.segunda:
                        t2, n2, l2 = c.segunda
                        a2 = f' · <a href="{html.escape(l2)}" target="_blank" rel="noopener">abrir</a>' if l2 else ""
                        texto += f"<br>2ª: {html.escape(brl(t2))} · {html.escape(n2[:28])}{a2}"
                elif c.situacao == "indisponivel":
                    texto = f"⚠️ nenhum dos seus links serve ({periodo})"
                else:
                    texto = f"⏳ preço ainda não buscado ({periodo})"
            else:
                texto = "↳ mesma reserva"
        elif n.tipo != "aviao" and n.tipo != n.sugerido:
            texto = "(você mudou)"
        saida[n.data] = {"tipo": n.tipo, "rotulo": nomes.get(n.tipo, n.tipo), "opcoes": opcoes, "texto": texto}
    return saida
