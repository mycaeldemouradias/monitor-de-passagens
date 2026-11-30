"""Painel do monitor de passagens (abre no navegador do Mac).

Abrir: dois cliques no aplicativo "Abrir painel" (chama painel/iniciar.sh), ou
  PYTHONPATH=src .venv/bin/python -m streamlit run painel/app.py
"""
from __future__ import annotations

import json
from html import escape as html_esc
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import altair as alt
import pandas as pd
import streamlit as st

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ / "src"))

from monitor.aeroportos import mesma_cidade, rotulo, todos as aeroportos  # noqa: E402
from monitor.calendario import (CORES_PRECO, CORES_PRECO_ESCURO, MESES, _quando, calendario_html, cidade_curta,  # noqa: E402
                               cor_da_faixa, cores_das_cidades, faixas_de_preco, ha_quanto, horas_desde,
                               locais_do_roteiro, resumo_do_historico,
                               menores_do_dia, noites_do_calendario, resumo_das_noites)
from monitor.config import CONFIG_PADRAO, Geral, carregar, expandir_datas, intervalo_min, ler_pausas  # noqa: E402
from monitor.models import DIAS  # noqa: E402
from monitor.regras import brl  # noqa: E402
from monitor.roteiro import Cenario, conflito, opcoes  # noqa: E402
from monitor.viagens import (consultas, criar_id, ler_viagens, salvar_pausas,  # noqa: E402
                             salvar_viagens)

# MONITOR_CONFIG / MONITOR_DADOS: só para testar o painel com cópias, sem mexer nos arquivos reais
CONFIG = Path(os.getenv("MONITOR_CONFIG") or CONFIG_PADRAO)
PASTA_CONFIG = CONFIG.parent
DADOS = Path(os.getenv("MONITOR_DADOS") or RAIZ / "data")
FUSO = "America/Recife"

FONTES_OK = {
    "google_flights": ("Google Flights", "referência de preço; cota limitada (~8 buscas por dia, somando tudo)"),
    "skiplagged": ("Skiplagged", "costuma ser o mais barato; traz horários, escalas e onde comprar"),
    "kayak": ("Kayak", "para comparar; traz só o menor preço da página"),
}
FONTES_BLOQUEADAS = {"latam": "LATAM", "gol": "Gol", "azul": "Azul", "decolar": "Decolar",
                     "skyscanner": "Skyscanner"}
NOMES_FONTES = {k: v[0] for k, v in FONTES_OK.items()} | FONTES_BLOQUEADAS
def partes_skiplagged(n_datas: int) -> int:
    """Em quantos computadores do GitHub o Skiplagged roda (o mesmo cálculo do job `planejar` do workflow)."""
    return min(60, max(6, -(-n_datas // 12)))


# ----------------------------------------------------------------- utilidades
def fmt_data(iso: str | date | None) -> str:
    if not iso:
        return ""
    d = iso if isinstance(iso, date) else date.fromisoformat(str(iso)[:10])
    return d.strftime("%d/%m/%Y")


def fmt_quando(iso: str) -> str:
    if not iso:
        return ""
    dt = datetime.fromisoformat(iso)
    return f"{DIAS[dt.weekday()]} {dt:%d/%m %H:%M}"


def fmt_conexoes(texto: str) -> str:
    return re.sub(r"(\w+) (\d+)min", lambda m: f"{m[1]} ({int(m[2]) // 60}h{int(m[2]) % 60:02d})",
                  texto or "")


def resumo_datas(spec) -> str:
    if isinstance(spec, dict):
        txt = f"{fmt_data(spec['de'])} a {fmt_data(spec['ate'])}"
        passo = int(spec.get("a_cada_dias", 1))
        return txt + (f", a cada {passo} dias" if passo > 1 else "")
    if isinstance(spec, list):
        return ", ".join(fmt_data(d) for d in expandir_datas(spec))
    return fmt_data(spec)


def nome_viagem(v: dict) -> str:
    return v.get("nome") or f"{v.get('origem')} → {v.get('destino')}"


def nomes_unicos(lista: list[dict]) -> dict[str, str]:
    """{id: nome}, sem nomes repetidos. As listas de escolha do Streamlit guardam o NOME: duas viagens com o
    mesmo nome (ex.: "CDG → OPO" de 16 a 18/02 e de 08 a 22/02) viravam a mesma depois do 1º clique, e uma
    sumia do calendário. Repetido ganha as datas; se ainda repetir, o código da viagem."""
    base = {v["id"]: nome_viagem(v) for v in lista}
    contagem = defaultdict(int)
    for n in base.values():
        contagem[n] += 1
    nomes = {}
    for v in lista:
        n = base[v["id"]]
        if contagem[n] > 1:
            try:
                n += f" ({resumo_datas(v['ida'])})"
            except Exception:  # noqa: BLE001
                pass
        nomes[v["id"]] = n
    contagem = defaultdict(int)
    for n in nomes.values():
        contagem[n] += 1
    return {i: (n + f" · {i}" if contagem[n] > 1 else n) for i, n in nomes.items()}


_SUFIXO_PAR = re.compile(r" \([A-Z]{3} → [A-Z]{3}\)$")


def irmas(v: dict, lista: list[dict]) -> list[dict]:
    """As viagens do mesmo grupo (cadastradas juntas com vários aeroportos), na ordem do arquivo."""
    if not v.get("grupo"):
        return [v]
    return [x for x in lista if x.get("grupo") == v["grupo"]] or [v]


def nome_grupo(sib: list[dict]) -> str:
    """Nome do cartão: o nome dado (sem o "(REC → GIG)" do fim) ou "REC → GIG · SDU"."""
    base = _SUFIXO_PAR.sub("", sib[0].get("nome") or "")
    if base:
        return base
    origens = list(dict.fromkeys(x["origem"] for x in sib))
    destinos = list(dict.fromkeys(x["destino"] for x in sib))
    return f"{' · '.join(origens)} → {' · '.join(destinos)}"


def geral() -> Geral:
    try:
        return carregar(CONFIG).geral
    except Exception:  # noqa: BLE001
        return Geral()


def viagens() -> list[dict]:
    return ler_viagens(CONFIG)


def gravar(lista: list[dict], ok: str) -> bool:
    try:
        salvar_viagens(CONFIG, lista)
    except ValueError as e:
        st.error("Não salvei, porque:\n\n" + "\n".join(f"- {x}" for x in str(e).splitlines()))
        return False
    st.toast(ok, icon="✅")
    return True


def frequencia(lista: list[dict], g: Geral) -> dict[str, str]:
    """Quantas vezes por dia cada data é atualizada, por fonte (estimativa)."""
    total: dict[str, int] = defaultdict(int)
    for v in lista:
        if v.get("ativa", True):
            try:
                n = len(consultas(v))
            except Exception:  # noqa: BLE001
                continue
            for f in v.get("fontes") or []:
                total[f] += n
    rodadas = 12  # o monitor roda a cada 2h
    texto = {}
    for f, n in total.items():
        if not n:
            continue
        if f == "google_flights":
            vezes = min(24 / g.google_flights_a_cada_horas, (g.orcamento_serpapi_mes / 30) / n)
        elif f == "skiplagged":
            # ~12 datas por computador (6 a 60, 20 ao mesmo tempo) + repescagens (ver .github/workflows/monitor.yml)
            vezes = rodadas * min(1, partes_skiplagged(n) * g.skiplagged_max_por_rodada / n)
        else:
            vezes = rodadas
        if vezes >= 1:
            quando = f"~{vezes:.0f}x por dia" if vezes >= 2 else f"~{vezes:.1f}x por dia".replace(".", ",")
        else:
            quando = f"1x a cada ~{1 / vezes:.0f} dias"
        texto[f] = f"{n} data(s) → cada uma atualizada {quando}"
    return texto


@st.cache_data
def _ler_csv(caminho: str, mtime: float) -> pd.DataFrame:
    try:
        df = pd.read_csv(caminho, dtype=str, keep_default_na=False)
    except pd.errors.EmptyDataError:  # arquivo vazio (0 bytes)
        return pd.DataFrame()
    df["preco"] = pd.to_numeric(df["preco"], errors="coerce")
    coleta = pd.to_datetime(df["data_hora_utc"], utc=True, errors="coerce", format="ISO8601")
    df["coleta"] = coleta.dt.tz_convert(FUSO).dt.tz_localize(None)
    return df.dropna(subset=["preco", "coleta"])


def historico() -> pd.DataFrame:
    arq = DADOS / "historico_precos.csv"
    if not arq.exists():
        return pd.DataFrame()
    df = _ler_csv(str(arq), arq.stat().st_mtime)
    # um nº de pessoas por viagem, sem misturar: em 29/11/2026 tudo passou de 1 para 2 adultos. Enquanto a
    # viagem não tem nenhum preço de 2 pessoas, continua mostrando os de 1 (ver adultos_em_uso)
    if not df.empty and "adultos" in df.columns:
        uso = adultos_em_uso(viagens())
        df = df[[str(uso.get(r, a or 1)) == (a or "1") for r, a in zip(df["rota_id"], df["adultos"])]]
    return df


def adultos_em_uso(lista: list[dict]) -> dict[str, int]:
    """Nº de pessoas dos preços mostrados de cada viagem: o escolhido no topo (👥 o cadastrado ou 👤 1), ou, se
    a viagem ainda não tem nenhum preço com ele, o que ela tiver. Quando chega a busca certa, troca sozinho."""
    quer_um = _sim_ler().get("pessoas", "grupo") == "1"
    arq = DADOS / "historico_precos.csv"
    if not arq.exists():
        return {v["id"]: _limitar(v.get("adultos") or 1, 1, 9) for v in lista}
    bruto = _ler_csv(str(arq), arq.stat().st_mtime)
    tem = {r: set(a) for r, a in bruto.groupby("rota_id")["adultos"].unique().items()} if not bruto.empty else {}
    saida = {}
    for v in lista:
        cadastro = _limitar(v.get("adultos") or 1, 1, 9)
        atual = 1 if quer_um else cadastro
        vistos = {int(a) for a in tem.get(v["id"], set()) if str(a).isdigit()}
        saida[v["id"]] = atual if atual in vistos or not vistos else (cadastro if cadastro in vistos else max(vistos))
    return saida


def sem_dados() -> None:
    st.info(
        "Ainda não há preços guardados.\n\n"
        "O histórico enche conforme o monitor roda no GitHub (a cada 2h). Para trazer os preços para cá, use "
        "**⬇️ Baixar preços novos** na tela **Salvar e publicar**. "
        "Os testes da tela **Testar uma viagem** não entram no histórico."
    )


def descricao_busca(linha) -> str:
    txt = fmt_data(linha["ida"])
    return txt + (f" → {fmt_data(linha['volta'])}" if linha["volta"] else " (só ida)")


def nomes_por_id() -> dict[str, str]:
    try:
        return nomes_unicos(viagens())
    except Exception:  # noqa: BLE001
        return {}


# ----------------------------------------------------------------- formulário
def _limitar(valor, minimo: int, maximo: int) -> int:
    """Valor salvo fora dos limites do formulário (ex.: queda de 90%) não pode derrubar a tela."""
    try:
        return min(max(int(round(float(valor))), minimo), maximo)
    except (TypeError, ValueError):
        return minimo


MAX_PARES = 12  # combinações origem × destino de uma vez (cada uma vira uma viagem)


def campo_aeroportos(titulo: str, codigos: list[str], chave: str) -> list[str]:
    """Um ou mais aeroportos. Cada combinação origem × destino vira uma viagem separada (busca individual)."""
    lista = aeroportos()
    opcoes = [c for c in codigos if c not in lista] + list(lista)
    return st.multiselect(titulo, opcoes, default=codigos, key=chave,
                          format_func=lambda c: f"{c} — {lista[c]}" if c in lista else f"{c} (fora da lista)",
                          placeholder="Digite a cidade, o aeroporto ou o código",
                          help=f"Pode escolher **mais de um** (ex.: CDG, ORY e BVA para Paris): cada aeroporto vira "
                               f"uma viagem separada, com as mesmas datas e regras, e cada uma é buscada à parte. "
                               f"São {len(lista):,} aeroportos comerciais do mundo; os mais usados aparecem primeiro. "
                               "Cidades de fora do Brasil podem estar em inglês (ex.: Lisbon).".replace(",", "."))


def campo_datas(chave: str, spec, titulo: str):
    """Devolve a especificação de datas do rotas.yaml (texto, intervalo ou lista) ou None."""
    hoje = date.today()
    datas = expandir_datas(spec) if spec else []
    minimo = min([hoje, *datas])
    padrao = datas[0] if datas else hoje + timedelta(days=30)
    modos = ["Uma data", "Período", "Datas avulsas"]
    inicial = 1 if isinstance(spec, dict) else 2 if isinstance(spec, list) and len(datas) > 1 else 0
    modo = st.radio(titulo, modos, index=inicial, horizontal=True, key=chave + "_modo",
                    help="Período = todos os dias entre duas datas. Datas avulsas = escolha dia por dia.")
    if modo == "Uma data":
        d = st.date_input("Data", value=padrao, min_value=minimo, format="DD/MM/YYYY", key=chave + "_uma")
        return d.isoformat() if d else None
    if modo == "Período":
        ini = date.fromisoformat(spec["de"]) if isinstance(spec, dict) else padrao
        fim = date.fromisoformat(spec["ate"]) if isinstance(spec, dict) else (datas[-1] if len(datas) > 1
                                                                            else padrao + timedelta(days=2))
        r = st.date_input("Do dia … até o dia … (clique na primeira e depois na última data)",
                          value=(ini, fim), min_value=minimo, format="DD/MM/YYYY", key=chave + "_per")
        if not isinstance(r, tuple) or len(r) < 2:
            st.caption("👉 Clique também na data final.")
            return None
        passo = st.number_input("Buscar a cada quantos dias?", 1, 30, key=chave + "_passo",
                                value=_limitar(spec.get("a_cada_dias", 1), 1, 30) if isinstance(spec, dict) else 1,
                                help="1 = todos os dias do período. 2 = um dia sim, outro não…")
        saida = {"de": r[0].isoformat(), "ate": r[1].isoformat()}
        if passo > 1:
            saida["a_cada_dias"] = int(passo)
        return saida
    tabela = pd.DataFrame({"Data": pd.to_datetime(datas or [padrao])})
    st.caption("Clique numa data para trocar; use a última linha (+) para acrescentar.")
    ed = st.data_editor(tabela, num_rows="dynamic", hide_index=True, key=chave + "_avul",
                        column_config={"Data": st.column_config.DateColumn(
                            "Data", format="DD/MM/YYYY", min_value=minimo)})
    escolhidas = sorted({pd.Timestamp(x).date() for x in ed["Data"].dropna()})
    return [d.isoformat() for d in escolhidas] or None


def escolher_fontes(atuais: list[str], chave: str) -> list[str]:
    st.markdown("**Onde procurar**")
    escolhidas = []
    for f, (nome, desc) in FONTES_OK.items():
        if st.checkbox(f"{nome} — {desc}", value=f in atuais, key=f"{chave}_f_{f}"):
            escolhidas.append(f)
    bloq_marcadas = [f for f in FONTES_BLOQUEADAS if f in atuais]
    with st.expander("Sites que bloquearam o robô no teste de 20/11/2026 (não recomendados)",
                     expanded=bool(bloq_marcadas)):
        st.caption("Esses sites recusaram o acesso automático. Se marcar, o monitor tenta, mas deve falhar.")
        for f, nome in FONTES_BLOQUEADAS.items():
            if st.checkbox(nome, value=f in atuais, key=f"{chave}_f_{f}"):
                escolhidas.append(f)
    return escolhidas


def limpar_formulario() -> None:
    for k in [k for k in st.session_state if str(k).startswith("form_")]:
        del st.session_state[k]
    st.session_state.pop("editando", None)


def formulario(v: dict | None, lista: list[dict], g: Geral) -> None:
    nova = v is None
    v = v or {}
    sib = irmas(v, lista) if v else []          # editando um grupo: todas as viagens dele juntas
    sib_ids = {x["id"] for x in sib}
    k = "form_" + (v.get("id") or "nova")
    st.subheader("➕ Nova viagem" if nova else f"✏️ Editar: {nome_grupo(sib)}")

    nome = st.text_input("Nome da viagem (para você reconhecer)", value=_SUFIXO_PAR.sub("", v.get("nome", "")),
                         placeholder="Ex.: Férias em São Paulo", key=k + "_nome")
    tem_volta = bool(v.get("volta") or v.get("duracao_dias"))
    tipo = st.radio("Tipo de passagem", ["Ida e volta", "Só ida"], index=0 if tem_volta else 1,
                    horizontal=True, key=k + "_tipo")
    c1, c2 = st.columns(2)
    with c1:
        origens = campo_aeroportos("Saindo de", list(dict.fromkeys(x["origem"] for x in sib)) or ["REC"], k + "_orig")
    with c2:
        destinos = campo_aeroportos("Indo para", list(dict.fromkeys(x["destino"] for x in sib)) or ["GRU"], k + "_dest")
    pares = [(o, d) for o in origens for d in destinos if o != d]
    if len(pares) > MAX_PARES:
        st.error(f"São {len(pares)} combinações de aeroportos: o máximo é {MAX_PARES} de uma vez. Confira os aeroportos "
                 "marcados (talvez algum tenha entrado sem querer).")
        pares = []
    elif len(pares) > 1:
        st.info(("Serão criadas" if nova else "Fica(m)") + f" **{len(pares)} viagens separadas** (uma busca "
                "para cada, com as mesmas datas, avisos e ligações): " + " · ".join(f"{o} → {d}" for o, d in pares)
                + ". No calendário cada uma aparece com o seu preço, e a mais barata do dia ganha a ★ verde.")
    tiradas = [x for x in sib if (x["origem"], x["destino"]) not in pares]
    if tiradas and pares:
        st.warning("Ao salvar, sai(em) deste grupo e é(são) excluída(s): "
                   + ", ".join(f"{x['origem']} → {x['destino']}" for x in tiradas)
                   + " (os preços já guardados continuam no histórico).")

    ida = campo_datas(k + "_ida", v.get("ida"), "Datas de ida")
    volta = duracao = None
    if tipo == "Ida e volta":
        modo = st.radio("Como escolher a volta", ["Data de volta", "Ficar um número de dias"],
                        index=1 if v.get("duracao_dias") else 0, horizontal=True, key=k + "_vmodo")
        if modo == "Data de volta":
            volta = campo_datas(k + "_volta", v.get("volta"), "Datas de volta")
        else:
            atual = v.get("duracao_dias") or [7]
            duracao = st.multiselect("Quantos dias de viagem? (pode marcar mais de um)", list(range(1, 61)),
                                     default=atual if isinstance(atual, list) else [atual], key=k + "_dur")

    c1, c2, c3 = st.columns(3)
    adultos = c1.number_input("Adultos", 1, 9, value=int(v.get("adultos", 1)), key=k + "_adultos")
    with c2:
        sem_ref = st.checkbox("Ainda não sei um valor de referência", key=k + "_semref",
                              value=not v.get("preco_alvo") and not nova,
                              help="Marque se você ainda não sabe quanto essa passagem costuma custar.")
        if sem_ref:
            alvo = 0
            st.caption("Sem problema: você será avisado quando o preço **cair** (novo menor preço ou queda abaixo "
                       "da média) e recebe o resumo diário. Quando tiver uma ideia de valor, volte aqui.")
        else:
            alvo = st.number_input("Me avise se ficar abaixo de (R$)", 1, 100_000, step=50, key=k + "_alvo",
                                   value=_limitar(v.get("preco_alvo") or 1000, 1, 100_000),
                                   help="Basta UMA regra para avisar. Na ida e volta, é o preço total.")
    queda = c3.number_input("…ou se cair este % abaixo da média", 5, 80, key=k + "_queda",
                            value=_limitar(v.get("queda_pct") or g.queda_pct_padrao, 5, 80))
    referencia_preco(v.get("id"))
    with st.expander("Como funcionam os avisos?"):
        st.markdown(REGRAS_TEXTO)
    fontes = escolher_fontes(v.get("fontes") or ["google_flights", "skiplagged"], k)

    st.markdown("**🔗 Ligação com outras viagens** (opcional)")
    outras = [x["id"] for x in lista if x.get("id") not in sib_ids]
    nomes_o = nomes_unicos(lista)
    atuais_dep = v.get("depois_de") or []
    atuais_dep = [atuais_dep] if isinstance(atuais_dep, str) else atuais_dep
    depois_de = st.multiselect("Esta viagem acontece depois de **qualquer uma** destas", outras, key=k + "_dep",
                               default=[x for x in atuais_dep if x in outras], format_func=lambda i: nomes_o.get(i, i),
                               placeholder="(nenhuma)",
                               help="Ex.: Rio→Tampa depois de REC→Galeão OU REC→Santos Dumont (vale a que você "
                                    "comprar). Serve só para AVISAR: quando você marcar voos que se chocam ou que "
                                    "não respeitam o intervalo (estadia mínima). Não esconde nenhum voo do calendário.")
    int_min = int_max = None
    if depois_de:
        st.caption("Intervalo entre a **chegada** daquela viagem e a **saída** desta:")
        int_min, int_max = campo_intervalo(k + "_int", intervalo_min(v),
                                           float(v["intervalo_max_horas"]) if v.get("intervalo_max_horas") else None)

    ids = {x["id"] for x in lista if x.get("id") not in sib_ids}
    varias = len(pares) > 1
    por_par = {(x["origem"], x["destino"]): x["id"] for x in sib}   # pares que já existiam mantêm o código
    ids |= {i for par, i in por_par.items() if par in pares}
    criadas = []
    for o, d in pares:
        nome_j = f"{nome.strip()} ({o} → {d})" if (varias and nome.strip()) else nome.strip()
        id_j = por_par.get((o, d)) or criar_id(nome_j or f"{o}-{d}", ids)
        ids.add(id_j)
        criadas.append({
            "id": id_j, "nome": nome_j, "ativa": v.get("ativa", True), "origem": o, "destino": d,
            "ida": ida, "volta": volta, "duracao_dias": duracao, "adultos": int(adultos),
            "preco_alvo": int(alvo) or None, "queda_pct": int(queda), "fontes": fontes,
            "depois_de": depois_de or None, "intervalo_min_horas": int_min if depois_de else None,
            "intervalo_max_horas": int_max if depois_de else None,
        })
    grupo = (v.get("grupo") or criadas[0]["id"]) if (varias and criadas) else None
    for c in criadas:
        c["grupo"] = grupo
    if criadas and ida and (tipo == "Só ida" or volta or duracao):
        try:
            cs = [c for x in criadas for c in consultas(x)]
            st.info(f"{'Estas viagens geram' if varias else 'Esta viagem gera'} **{len(cs)} busca(s)** em cada fonte marcada.")
            with st.expander("Ver as buscas"):
                st.write("\n".join(f"- {c.descricao()}" for c in cs) or "Nenhuma (as datas já passaram).")
        except Exception as e:  # noqa: BLE001
            st.warning(f"Datas incompletas: {e}")

    b1, b2, _ = st.columns([1, 1, 4])
    if b1.button("💾 Salvar", type="primary", key=k + "_salvar"):
        if not criadas:
            st.error("Escolha ao menos um aeroporto de saída e um de chegada (diferentes).")
            return
        if tipo == "Ida e volta" and not (volta or duracao):
            st.error("Escolha a volta (data ou número de dias), ou marque **Só ida**.")
            return
        # o grupo entra no lugar onde estava (ou no fim, se é novo)
        pos = next((i for i, x in enumerate(lista) if x["id"] in sib_ids), len(lista))
        novas = ([x for x in lista[:pos] if x["id"] not in sib_ids] + criadas
                 + [x for x in lista[pos:] if x["id"] not in sib_ids])
        if sib_ids:
            # viagens que vinham depois deste grupo valem depois de qualquer aeroporto dele (ex.: chegou em ORY
            # em vez de CDG); as que saíram do grupo saem das ligações
            agora_ids = [c["id"] for c in criadas]
            for x in novas:
                deps = x.get("depois_de")
                deps = [deps] if isinstance(deps, str) else list(deps or [])
                if set(deps) & sib_ids:
                    deps = [d for d in deps if d not in sib_ids or d in agora_ids]
                    x["depois_de"] = deps + [i for i in agora_ids if i not in deps]
        if gravar(novas, f"{len(criadas)} viagens salvas no Mac" if varias else "Viagem salva no Mac"):
            limpar_formulario()
            st.rerun()
    if b2.button("Cancelar", key=k + "_cancelar"):
        limpar_formulario()
        st.rerun()


@st.dialog("Excluir viagem")
def confirmar_exclusao(id_: str) -> None:
    lista = viagens()
    v = next((x for x in lista if x["id"] == id_), None)
    if v is None:
        st.rerun()
    sib = irmas(v, lista)
    fora = {x["id"] for x in sib}
    ligadas = [x for x in lista if x["id"] not in fora and fora & set(
        x.get("depois_de") if isinstance(x.get("depois_de"), list) else [x.get("depois_de")])]
    st.write(f"Excluir **{nome_grupo(sib)}**"
             + (f" (as {len(sib)} viagens: " + ", ".join(f"{x['origem']} → {x['destino']}" for x in sib) + ")"
                if len(sib) > 1 else "")
             + "? Os preços já guardados continuam no histórico.")
    if ligadas:
        st.warning("Estas viagens estão ligadas a ela e vão perder essa ligação: "
                   + ", ".join(nome_viagem(x) for x in ligadas))
    if st.button("Sim, excluir", type="primary"):
        restantes = []
        for x in lista:
            if x["id"] in fora:
                continue
            deps = x.get("depois_de")
            if deps:
                deps = [d for d in (deps if isinstance(deps, list) else [deps]) if d not in fora]
                x["depois_de"] = deps or None
                if not deps:
                    x["intervalo_min_horas"] = x["intervalo_max_horas"] = None
            restantes.append(x)
        if gravar(restantes, "Viagem excluída"):
            st.rerun()


def alternar_viagem(id_: str, chave: str) -> None:
    lista = viagens()
    v = next((x for x in lista if x["id"] == id_), {"id": id_})
    fora = {x["id"] for x in irmas(v, lista)}
    for x in lista:
        if x["id"] in fora:
            x["ativa"] = bool(st.session_state[chave])
    try:
        salvar_viagens(CONFIG, lista)
        st.toast("Ligada" if st.session_state[chave] else "Desligada", icon="✅")
    except ValueError as e:
        st.session_state["erro_toggle"] = str(e)
        st.session_state[chave] = not st.session_state[chave]  # não salvou: o botão volta para onde estava


# ----------------------------------------------------------------- telas
def mostrar_precos(df: pd.DataFrame, id_: str) -> None:
    """Menor preço das últimas 24h e menor já visto, no cartão da viagem (só a configuração atual)."""
    d = df[df["rota_id"] == id_] if not df.empty else df
    if not d.empty:
        v = next((x for x in viagens() if x["id"] == id_), None)
        if v:
            try:
                d = d[d["chave"].isin({c.chave for c in consultas(v)})]
            except Exception:  # noqa: BLE001
                pass
    if d.empty:
        st.caption("💰 Ainda sem preço coletado. (Depois das rodadas, use ⬇️ Baixar preços novos em Salvar e publicar.)")
        return
    recentes = d[d["coleta"] >= d["coleta"].max() - pd.Timedelta(hours=24)]
    m, menor = recentes.loc[recentes["preco"].idxmin()], d.loc[d["preco"].idxmin()]
    onde = NOMES_FONTES.get(m["fonte"], m["fonte"]) + (f" ({m['vendedor']})" if m.get("vendedor") else "")
    st.markdown(f"💰 **{brl(m['preco'])}** · {descricao_busca(m)} · {onde} — menor preço das últimas 24h")
    st.caption(f"Menor já visto: {brl(menor['preco'])} ({descricao_busca(menor)}) · última coleta: "
               f"{d['coleta'].max():%d/%m %H:%M} · {len(d)} preço(s) guardados")


REGRAS_TEXTO = (
    "Você recebe aviso quando **qualquer uma** destas acontecer (é \"ou\", não \"e\"):\n"
    "1. o preço fica **igual ou abaixo** do valor de aviso (0 = não usar esta regra);\n"
    "2. aparece o **menor preço já visto** para aquela data (a partir da 3ª leitura);\n"
    "3. o preço cai **X%** abaixo da média dos últimos 14 dias.\n\n"
    "O mesmo aviso não se repete por 72h, a não ser que o preço caia mais. **Sem referência de preço?** "
    "Deixe 0: as regras 2 e 3 avisam sozinhas quando o preço cair. E todo dia, a partir das 7h, chega o "
    "resumo com o menor preço de cada viagem."
)


def referencia_preco(id_: str | None) -> None:
    df = historico()
    if not id_ or df.empty or id_ not in set(df["rota_id"]):
        st.caption("Referência de preço: aparece aqui depois das primeiras coletas desta viagem.")
        return
    d = df[df["rota_id"] == id_]
    texto = f"Referência: menor preço encontrado até agora **{brl(d['preco'].min())}**"
    tipicos = d.loc[d["nivel_preco"].str.contains("típico", na=False), "nivel_preco"]
    if not tipicos.empty:
        texto += f"; Google Flights: {tipicos.iloc[-1]}"
    st.caption(texto + ".")


def tela_viagens() -> None:
    cabecalho("✈️ Minhas viagens", "As viagens que o monitor procura: datas, avisos de preço e o preço mais recente de cada uma.",
              "- **➕ Nova viagem** cadastra; dá para pôr vários aeroportos de saída e de chegada (cada par vira uma busca).\n"
              "- **Ligada** liga/desliga a busca (vale no GitHub depois de publicar).\n"
              "- 📅 abre o calendário só com esta viagem · 📈 abre o gráfico de preços · ✏️ editar · 🧪 testar · 🗑️ excluir.")
    g = geral()
    try:
        lista = viagens()
    except Exception as e:  # noqa: BLE001
        st.error(f"Não consegui ler o config/rotas.yaml: {e}")
        return
    if erro := st.session_state.pop("erro_toggle", None):
        st.error(erro)

    editando = st.session_state.get("editando")
    if editando:
        v = None if editando == "__nova__" else next((x for x in lista if x["id"] == editando), None)
        formulario(v, lista, g)
        return

    if st.button("➕ Nova viagem", type="primary"):
        limpar_formulario()
        st.session_state["editando"] = "__nova__"
        st.rerun()
    if not lista:
        st.info("Nenhuma viagem cadastrada ainda.")

    def datas_da(v: dict) -> list[date]:
        try:
            return [c.ida for c in consultas(v)]
        except Exception:  # noqa: BLE001
            return []
    meses_v = sorted({(d.year, d.month) for v in lista for d in datas_da(v)})
    c1, c2 = st.columns(2)
    ordem = c1.selectbox("Ordenar por", ["Data da viagem (mais cedo primeiro)", "Data da viagem (mais tarde primeiro)",
                                         "Nome", "Ordem em que cadastrei"], key="viagens_ordem")
    filtro = c2.multiselect("Mostrar só as viagens de", meses_v, key="viagens_meses", placeholder="Todos os meses",
                            format_func=lambda m: f"{MESES[m[1] - 1]} de {m[0]}")
    mostrar = [v for v in lista if not filtro or any((d.year, d.month) in filtro for d in datas_da(v))]
    if ordem.startswith("Data"):
        mostrar.sort(key=lambda v: min(datas_da(v), default=date.max), reverse="tarde" in ordem)
    elif ordem == "Nome":
        mostrar.sort(key=lambda v: nome_viagem(v).lower())
    if filtro:
        st.caption(f"Mostrando {len(mostrar)} de {len(lista)} viagens.")

    df = historico()
    vistos_g: set[str] = set()
    for v in mostrar:
        if v.get("grupo") in vistos_g:
            continue
        sib = irmas(v, lista)
        if v.get("grupo"):
            vistos_g.add(v["grupo"])
        with st.container(border=True):
            c1, c2 = st.columns([5, 2])
            ida_volta = bool(v.get("volta") or v.get("duracao_dias"))
            with c1:
                st.markdown(f"#### {nome_grupo(sib)}")
                for x in sib:
                    st.markdown(f"{rotulo(x['origem'])} → {rotulo(x['destino'])}")
                if len(sib) > 1:
                    st.caption(f"✈️ {len(sib)} aeroportos: cada um é buscado à parte e aparece separado no calendário.")
                partes = [("Ida e volta" if ida_volta else "Só ida"), f"Ida: {resumo_datas(v['ida'])}"]
                if v.get("volta"):
                    partes.append(f"Volta: {resumo_datas(v['volta'])}")
                if v.get("duracao_dias"):
                    d = v["duracao_dias"]
                    partes.append(f"Ficar: {', '.join(map(str, d if isinstance(d, list) else [d]))} dias")
                partes.append(f"{v.get('adultos', 1)} adulto(s)")
                if v.get("preco_alvo"):
                    partes.append(f"aviso abaixo de {brl(float(v['preco_alvo']))}")
                st.caption(" · ".join(partes))
                fontes = ", ".join(NOMES_FONTES.get(f, f) for f in v.get("fontes") or [])
                try:
                    n = sum(len(consultas(x)) for x in sib)
                    st.caption(f"Fontes: {fontes} · {n} busca(s) por fonte"
                               + (" — ⚠️ todas as datas já passaram" if n == 0 else ""))
                except Exception as e:  # noqa: BLE001
                    st.caption(f"Fontes: {fontes} · ⚠️ {e}")
                if v.get("depois_de"):
                    from monitor.roteiro import _intervalo_txt
                    deps = v["depois_de"] if isinstance(v["depois_de"], list) else [v["depois_de"]]
                    quais = " ou ".join(next((nome_viagem(x) for x in lista if x["id"] == d), d) for d in deps)
                    st.caption(f"🔗 Depois de **{quais}**, com "
                               + _intervalo_txt(intervalo_min(v),
                                                float(v["intervalo_max_horas"]) if v.get("intervalo_max_horas") else None))
                for x in sib:
                    if len(sib) > 1:
                        st.markdown(f"**{x['origem']} → {x['destino']}**")
                    mostrar_precos(df, x["id"])
            with c2:
                chave = f"tg_viagem_{v['id']}"
                st.toggle("Ligada", value=bool(v.get("ativa", True)), key=chave,
                          on_change=alternar_viagem, args=(v["id"], chave),
                          help="Desligada = o monitor não procura esta viagem (a partir da próxima rodada).")
                g1, g2, b1, b2, b3 = st.columns(5, gap="small")
                if g1.button("📅", key=f"cal_{v['id']}", help="Ver no calendário (só esta viagem)", use_container_width=True):
                    ir_para_calendario([x["id"] for x in sib])
                if g2.button("📈", key=f"gr_{v['id']}", help="Ver o gráfico de preços", use_container_width=True):
                    ir_para_grafico(v["id"])
                if b1.button("✏️", key=f"ed_{v['id']}", help="Editar", use_container_width=True):
                    limpar_formulario()
                    st.session_state["editando"] = v["id"]
                    st.rerun()
                if b2.button("🧪", key=f"te_{v['id']}", help="Testar agora", use_container_width=True):
                    st.session_state["testar_sel"] = v["id"]
                    st.switch_page(PAGINAS["testar"])
                if b3.button("🗑️", key=f"ex_{v['id']}", help="Excluir", use_container_width=True):
                    confirmar_exclusao(v["id"])

    freq = frequencia(lista, g)
    if freq:
        with st.container(border=True):
            st.markdown("**Com as viagens ligadas, a frequência de atualização fica assim:**")
            for f, txt in freq.items():
                st.markdown(f"- **{NOMES_FONTES.get(f, f)}:** {txt}")
            st.caption("Google Flights: o plano gratuito permite ~8 buscas por dia no total. Quanto mais datas, "
                       "menos vezes cada uma é atualizada. Skiplagged: a cada 2h, 1 computador para cada ~12 datas "
                       "(até 20 ao mesmo tempo; os demais entram na fila e começam assim que um termina), mais 2 "
                       "repescagens para as que faltarem.")


def _rotas_obj(lista: list[dict]) -> list:
    from monitor.config import _rota
    saida = []
    for v in lista:
        try:
            saida.append(_rota(v, Geral()))
        except Exception:  # noqa: BLE001
            pass
    return saida


def _mostrar_cenario(cen: Cenario, nomes: dict) -> None:
    for a, prox in zip(cen.trechos, cen.trechos[1:] + [None]):
        onde = NOMES_FONTES.get(a.fonte, a.fonte) + (f" ({a.vendedor})" if a.vendedor else "")
        st.markdown(f"✈️ **{a.origem} → {a.destino}** ({nomes.get(a.rota_id, a.rota_id)}) · sai {_quando(a.partida)} · "
                    f"chega {_quando(a.chegada)} · **{brl(a.preco)}** · {onde}"
                    + (f" · [abrir]({a.link})" if a.link else ""))
        if prox:
            horas = (prox.partida - a.chegada).total_seconds() / 3600
            tempo = f"{horas / 24:.1f} dias".replace(".", ",") if horas >= 24 else f"{horas:.0f}h"
            st.caption(f"📍 Em {cidade_curta(a.destino)}: de {_quando(a.chegada)} a {_quando(prox.partida)} ({tempo})")
    st.caption(f"Total: **{brl(cen.total)}**. Preços da última coleta de cada data; podem ter mudado. "
               "Bilhetes separados: se um voo atrasar, o seguinte não é protegido.")


def _escolher_cenario(cs: list[Cenario], chave: str, totais: list | None = None) -> Cenario:
    def rotulo_c(i: int) -> str:
        c = cs[i]
        valor = brl(c.total)
        if totais:
            rt = totais[i]
            valor = (f"{brl(rt.total)} por pessoa · {brl(rt.total_grupo)} para {rt.pessoas} (por pessoa: voos "
                     f"{brl(rt.voos_pp)} + hospedagem {brl(rt.hosp_pp)}"
                     + (f"; {rt.sem_preco} reserva(s) sem preço" if rt.sem_preco else "") + ")")
        return f"{i + 1}º · {valor} · termina em {cidade_curta(c.trechos[-1].destino)} · " + " | ".join(
            f"{o.origem}→{o.destino} {o.partida:%d/%m %H:%M}" for o in c.trechos)
    i = st.radio("Escolha um para ver no calendário", range(len(cs)), format_func=rotulo_c, key=chave)
    return cs[i]


def ligacoes_impossiveis(rotas: list, voos: dict, nomes: dict) -> list[str]:
    from monitor.roteiro import _intervalo_txt, _usaveis, combinar
    saida = []
    por = {r.id: r for r in rotas if r.ativa}
    for r in por.values():
        for a in r.depois_de:
            va, vb = _usaveis(voos.get(a, {})), _usaveis(voos.get(r.id, {}))
            if a not in por or not va or not vb:
                continue
            if combinar([va, vb], [(r.intervalo_min_horas, r.intervalo_max_horas)], 1):
                continue
            chegada, saida_b = min(o.chegada for o in va), max(o.partida for o in vb)
            if saida_b <= chegada:
                motivo = (f"as datas de **{nomes.get(r.id)}** ({min(o.data for o in vb):%d/%m/%Y} a "
                          f"{max(o.data for o in vb):%d/%m/%Y}) são antes da chegada de **{nomes.get(a)}** "
                          f"({chegada:%d/%m/%Y}). Será que a data foi escolhida errada?")
            else:
                motivo = (f"nenhum voo de **{nomes.get(r.id)}** sai {_intervalo_txt(r.intervalo_min_horas, r.intervalo_max_horas)} "
                          f"depois de **{nomes.get(a)}** chegar")
                if r.intervalo_max_horas and r.intervalo_max_horas < 24:
                    motivo += f" (o máximo está em {r.intervalo_max_horas:g} **horas**; era para ser dias?)"
            saida.append(motivo)
    return saida


def dados_atuais(df: pd.DataFrame, lista: list[dict]) -> tuple[dict, dict]:
    """Preços (mais barato por data) e voos guardados, só nas datas que as viagens ativas têm AGORA.

    O histórico guarda também datas antigas (de antes de você mudar uma viagem): elas ficam de fora.
    """
    from monitor.roteiro import ler_voos, todos_os_voos
    chaves = chaves_atuais(lista)
    op = opcoes(r for r in df.to_dict("records") if r.get("chave") in chaves)
    voos = todos_os_voos(op, ler_voos(DADOS / "voos.json"))
    voos = {r: {d: [o for o in l if o.chave in chaves] for d, l in dias.items()} for r, dias in voos.items()}
    voos = {r: {d: l for d, l in dias.items() if l} for r, dias in voos.items()}
    return {r: d for r, d in op.items() if d}, {r: d for r, d in voos.items() if d}


def chaves_atuais(lista: list[dict]) -> set[str]:
    """As buscas exatas que as viagens ativas fazem AGORA (datas, volta, adultos). Preços de configurações
    antigas (ex.: antes de mudar a data ou o nº de adultos) ficam de fora."""
    chaves: set[str] = set()
    uso = adultos_em_uso(lista)
    for v in lista:
        if v.get("ativa", True):
            try:
                chaves |= {c.chave.rsplit("|", 1)[0] + f"|{uso.get(v['id'], c.adultos)}" for c in consultas(v)}
            except Exception:  # noqa: BLE001
                pass
    return chaves


def visao_limpa(chave: str, marcados: list[str]) -> set | None:
    """Botão "Visão limpa": o calendário mostra só os voos escolhidos. Devolve {(viagem, data)} ou None."""
    limpa = st.toggle("🧹 Visão limpa", key=chave,
                      help="Mostra só os voos escolhidos e esconde as outras passagens. Desligue para voltar a ver todas.")
    if not limpa:
        return None
    if not marcados:
        st.caption("Nenhum voo escolhido ainda: mostrando todas as passagens.")
        return None
    return {(x.split("|")[0], date.fromisoformat(x.split("|")[1])) for x in marcados}


def meses_da_visao(meses_sel: list[tuple[int, int]], somente: set | None) -> list[tuple[int, int]]:
    """Na visão limpa, os meses dos voos escolhidos (mesmo que não estejam no filtro de meses)."""
    return sorted({(d.year, d.month) for _, d in somente}) if somente else meses_sel


def filtro_meses(meses: list[tuple[int, int]], chave: str) -> list[tuple[int, int]]:
    """Escolher quais meses mostrar (um ou vários). Padrão: a partir do mês atual."""
    hoje = date.today()
    padrao = [m for m in meses if m >= (hoje.year, hoje.month)] or meses
    escolha = st.multiselect("Meses", meses, default=padrao, key=chave, placeholder="Escolha os meses",
                             format_func=lambda m: f"{MESES[m[1] - 1]} de {m[0]}")
    return sorted(escolha)


_calendario_clicavel = None


def calendario_clicavel(html_cal: str, selecionados: list[str], chave: str) -> tuple[list[str], dict | None]:
    """(voos marcados, noite trocada agora ou None). A noite vem como {data, tipo, t}."""
    global _calendario_clicavel
    if _calendario_clicavel is None:
        import streamlit.components.v1 as components
        _calendario_clicavel = components.declare_component(
            "calendario_clicavel", path=str(Path(__file__).resolve().parent / "componentes" / "calendario"))
    valor = _calendario_clicavel(html=html_cal, selecionados=selecionados, key=chave, default=None,
                                 cor_titulo="#fafafa" if tema_atual() == "escuro" else "#111827")
    if not valor:
        return selecionados, None
    noite = valor.get("noite")
    if noite and st.session_state.get(chave + "_ultima_noite") != noite.get("t"):
        st.session_state[chave + "_ultima_noite"] = noite.get("t")
    else:
        noite = None
    # o componente repete o último clique a cada atualização da página: só vale quando muda. Com dois
    # calendários na mesma página, o valor antigo de um desfaria o clique feito no outro.
    marca = valor.get("t") or (noite or {}).get("t")
    if marca is not None and marca == st.session_state.get(chave + "_ultimo_clique"):
        return selecionados, noite
    st.session_state[chave + "_ultimo_clique"] = marca
    if valor.get("dia"):  # clique num dia / "+N voos": quem chamou abre a janela do dia
        st.session_state[chave + "_dia"] = valor["dia"]
        return selecionados, noite
    return list(valor.get("voos") or []), noite


def trocar_noite(escolhas: dict, noite: dict, ns: list) -> dict:
    """Guarda a troca de uma noite (se voltou à sugestão, esquece a troca)."""
    novo = dict(escolhas)
    sug = next((n.sugerido for n in ns if n.data.isoformat() == noite["data"]), None)
    if noite["tipo"] == sug:
        novo.pop(noite["data"], None)
    else:
        novo[noite["data"]] = noite["tipo"]
    return novo


def adultos_por_viagem(lista: list[dict]) -> dict[str, int]:
    """Nº de pessoas dos preços mostrados (para dividir o total da busca por pessoa)."""
    return adultos_em_uso(lista)


def mostrar_total_hospedagem(voos_pp: float, hosp: float, sem_preco: int, cs: list, cfg, precos: dict) -> None:
    """Por pessoa e para o grupo (passagens de 1 pessoa × pessoas + hospedagem), e um botão para buscar agora
    (no Mac) os preços de hospedagem que faltam."""
    n = cfg.hospedes
    col, lado = st.columns([3, 1.3])
    with col:
        def estadia(div: int) -> str:  # sem preço ainda: "a buscar" (nunca R$ 0,00 como se fosse de graça)
            if sem_preco and not hosp:
                return "a buscar"
            return brl(hosp / div) + (f" + {sem_preco} a buscar" if sem_preco else "")
        linhas = "".join(
            f"<tr><td><b>{titulo}</b></td><td>{brl(voos_pp * mult)}</td><td>{estadia(div)}</td>"
            f"<td><b>{brl(voos_pp * mult + hosp / div)}</b>{' + hospedagem a buscar' if sem_preco else ''}</td></tr>"
            for titulo, mult, div in (("👤 Por pessoa", 1, n), (f"👥 Para {n} pessoas", n, 1)))
        st.markdown(
            '<table style="width:100%;font-size:1.15rem;border-collapse:collapse"><tr style="font-size:.85rem;opacity:.75">'
            "<td></td><td>✈️ Voos</td><td>🏠 Hospedagem</td><td>Total</td></tr>" + linhas + "</table>",
            unsafe_allow_html=True)
        st.caption(f"Hospedagem: a opção mais barata entre os seus links para as noites marcadas 🌙; a 2ª mais barata aparece no "
                   f"calendário, só para comparar (o anúncio cobra "
                   f"pelas {n} pessoas; por pessoa = dividido por {n}). Passagens: o preço buscado é por pessoa; para "
                   f"{n}, multiplicado por {n} (se restar só 1 lugar naquele preço, o 2º pode sair mais caro).")
    with lado:
        buscar_hospedagem_faltando(sem_preco, cs, cfg, precos)


def buscar_hospedagem_faltando(sem_preco: int, cs: list, cfg, precos: dict) -> None:
    """Aviso "total incompleto" + busca (aqui no Mac) dos preços de hospedagem que faltam."""
    from monitor.hospedagem import buscar, gravar_precos, juntar, ler_precos, pedidos_faltando
    faltam = pedidos_faltando([c.reserva for c in cs if c.total is None and c.situacao == "sem_preco"], cfg, precos, 1e9)
    if sem_preco:
        st.warning(f"⏳ Falta o preço de {sem_preco} hospedagem(ns): o total está incompleto.")
    # só busca com um clique: abrir uma página nunca pode buscar nem gastar nada (pedido de 28/11/2026)
    if faltam and st.button(f"🔎 Buscar agora ({len(faltam)} consulta(s), ~{len(faltam) * 12 // 60 + 1} min)",
                            key=f"buscar_hosp_{len(faltam)}",
                            help="Busca no Airbnb/Booking, aqui no Mac, o preço das hospedagens que faltam."):
        pedidos = faltam
        arq = DADOS / "hospedagens.json"
        with st.spinner(f"Buscando o preço da hospedagem no Airbnb/Booking ({len(pedidos)} consulta(s), "
                        f"~{len(pedidos) * 12 // 60 + 1} min)…"):
            dados = ler_precos(arq)
            ok, falhas = buscar(pedidos, cfg.hospedes, dados["precos"], aviso=lambda _m: None)
            gravar_precos(juntar(ler_precos(arq), dados), arq)
        st.toast(f"Hospedagem: {ok} preço(s) encontrado(s)" + (f", {falhas} sem resposta" if falhas else ""), icon="🏠")
        st.rerun()




def acompanhar_salvas() -> None:
    """Passa ao cadastro de hospedagem as reservas dos roteiros guardados: assim o GitHub também busca (e atualiza)
    o preço delas, e não só o dos roteiros sugeridos. Vale no GitHub depois de ☁️ Salvar e publicar."""
    from monitor.hospedagem import Reserva, gravar_config
    cfg, _ = hospedagem_atual()
    if not cfg:
        return
    vistas = []
    for sim in _sim_ler()["salvas"].values():
        for g, e, s in sim.get("reservas") or []:
            r = Reserva(g, date.fromisoformat(e), date.fromisoformat(s))
            if r not in vistas:
                vistas.append(r)
    if vistas != cfg.acompanhar:
        cfg.acompanhar = vistas
        gravar_config(cfg, PASTA_CONFIG / "hospedagens.yaml")


def hospedagem_salva(sim: dict, cfg, precos: dict) -> tuple[float, int]:
    """(hospedagem com os preços de agora, reservas sem preço) de uma simulação guardada."""
    from monitor.hospedagem import Reserva, custo, total_hospedagem
    if not cfg or "reservas" not in sim:
        return sim.get("hospedagem") or 0.0, 0
    return total_hospedagem([custo(Reserva(g, date.fromisoformat(e), date.fromisoformat(s)), cfg, precos)
                             for g, e, s in sim["reservas"]])


def hospedagem_atual():
    """(config, preços) das hospedagens; config None se não houver cadastro."""
    from monitor.hospedagem import ARQ_CONFIG, ARQ_PRECOS, ler_config, ler_precos
    try:
        cfg = ler_config(PASTA_CONFIG / ARQ_CONFIG.name)
    except Exception:  # noqa: BLE001
        cfg = None
    return cfg, ler_precos(DADOS / ARQ_PRECOS.name)["precos"]


ARQ_SIMULACOES = Path(__file__).resolve().parent / "simulacoes.json"  # só no Mac (fora do Git)


CSS_COMUM = """<style>
/* todas as abas: menos espaço vazio no topo; preço nunca separado do R$ */
.block-container{padding-top:1.6rem}
.rs{white-space:nowrap}
h1{padding-top:.2rem}
</style>"""


def tema_atual() -> str:
    """"escuro" ou "claro": a escolha do botão no topo (guardada em painel/simulacoes.json)."""
    return st.session_state.get("_tema", "escuro")


def escolher_tema() -> None:
    """Botão 🌙/☀️ no topo de todas as páginas. A escolha vale para o painel todo e fica guardada."""
    pref = _sim_ler().get("tema", "escuro")
    st.session_state["_tema"] = pref
    base = "light" if pref == "claro" else "dark"
    if st._config.get_option("theme.base") != base:  # o Streamlit não tem troca de tema oficial em execução
        st._config.set_option("theme.base", base)
        st.rerun()
    st.markdown(CSS_COMUM, unsafe_allow_html=True)
    with st.container(horizontal=True, horizontal_alignment="right"):
        pess = _sim_ler().get("pessoas", "grupo")
        nova_p = st.segmented_control("Preços para", ["grupo", "1"], default=pess, key="pessoas_painel",
                                      label_visibility="collapsed",
                                      help="As buscas alternam: uma rodada com 2 pessoas, a seguinte com 1. Escolha "
                                           "quais preços ver. Se uma viagem ainda não tem o preço pedido, mostra o outro "
                                           "(o aviso ⏳ na lateral diz quantas).",
                                      format_func=lambda t: "👥 2 pessoas" if t == "grupo" else "👤 1 pessoa")
        novo = st.segmented_control("Tema", ["escuro", "claro"], default=pref, key="tema_painel",
                                    label_visibility="collapsed",
                                    format_func=lambda t: "🌙 Escuro" if t == "escuro" else "☀️ Claro")
    if nova_p and nova_p != pess:
        arq = _sim_ler()
        arq["pessoas"] = nova_p
        _sim_gravar(arq)
        st.rerun()
    if novo and novo != pref:
        arq = _sim_ler()
        arq["tema"] = novo
        _sim_gravar(arq)
        st.rerun()


def _sim_ler() -> dict:
    try:
        d = json.loads(ARQ_SIMULACOES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    return {**d, "atual": d.get("atual") or {"marcados": [], "voos": {}, "noites": {}},
            "salvas": d.get("salvas") or {}, "calendario": d.get("calendario") or {}}


def _sim_gravar(d: dict) -> None:
    ARQ_SIMULACOES.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def _sim_carregar(sim: dict) -> None:
    """Põe uma simulação (marcados + voo escolhido em cada um) na tela; os voos entram na próxima rodada."""
    for k in [k for k in st.session_state if str(k).startswith("sim_voo_")]:
        del st.session_state[k]
    st.session_state["sim_marcados"] = list(sim.get("marcados") or [])
    st.session_state["sim_pendente_voos"] = dict(sim.get("voos") or {})
    st.session_state["sim_noites"] = dict(sim.get("noites") or {})


def abrir_no_simulador(cen: Cenario) -> None:
    _sim_carregar({"marcados": [f"{o.rota_id}|{o.data.isoformat()}" for o in cen.trechos],
                   "voos": {f"{o.rota_id}|{o.data.isoformat()}": o.partida.isoformat() for o in cen.trechos}})
    st.session_state["sim_carregado"] = True
    st.switch_page(PAGINAS["simulador"])


def problemas_da_simulacao(escolhidos: list, rotas_lig: dict, nomes: dict) -> dict:
    """{(viagem, data): (tipo, motivo)} dos voos marcados com problema.

    tipo "sobrepoe": sai antes de o voo anterior chegar (choque de verdade).
    tipo "ligacao": não respeita a ligação que você marcou na viagem (falta a anterior ou intervalo fora).
    """
    from monitor.roteiro import _intervalo_txt, encaixa

    def tempo(h: float) -> str:
        return f"{h / 24:.1f} dias".replace(".", ",") if h >= 24 else f"{h:.0f}h"
    saida: dict = {}
    anterior, feitos = None, []
    for _x, r, d, _l, o in escolhidos:
        rotulo_v = f"{o.origem}→{o.destino} {d:%d/%m}"
        if anterior and anterior.chegada and o.partida and o.partida < anterior.chegada:
            saida[(r, d)] = ("sobrepoe", f"{rotulo_v} sai {o.partida:%d/%m %H:%M}, antes de {anterior.origem}→"
                                         f"{anterior.destino} chegar ({anterior.chegada:%d/%m %H:%M})")
        lig = rotas_lig.get(r)
        if (r, d) not in saida and lig and lig.depois_de:
            antes = [p for p in feitos if p.rota_id in lig.depois_de]
            quais = " ou ".join(nomes.get(a, a) for a in lig.depois_de)
            regra = _intervalo_txt(lig.intervalo_min_horas, lig.intervalo_max_horas)
            if not antes:
                saida[(r, d)] = ("ligacao", f"{rotulo_v}: na ligação que você marcou, antes dele vem {quais}, e "
                                            "nenhuma delas está marcada")
            elif not any(encaixa(p, o, lig.intervalo_min_horas, lig.intervalo_max_horas) for p in antes):
                p = antes[-1]
                h = (o.partida - p.chegada).total_seconds() / 3600 if p.chegada and o.partida else 0
                saida[(r, d)] = ("ligacao", f"{rotulo_v}: a ligação que você marcou pede {regra} depois da chegada de "
                                            f"{p.origem}→{p.destino} ({p.chegada:%d/%m %H:%M}); aqui são {tempo(h)}. "
                                            "Não é choque de horário: se quiser, ajuste o intervalo no ✏️ da viagem")
        anterior = o
        feitos.append(o)
    return saida


def _diferenca(valor: float) -> str:
    """'-R$ 267,21' / '+R$ 50,00' (o sinal na frente faz a seta do st.metric apontar certo)."""
    return ("-" if valor < 0 else "+") + brl(abs(valor))


def mostrar_problemas(problemas: dict, escolhidos: list, chave_ok: str = "") -> None:
    sobre = [m for t, m in problemas.values() if t == "sobrepoe"]
    fora = [m for t, m in problemas.values() if t == "ligacao"]
    if sobre:
        st.error("❌ **Choque de horário:**  \n" + "  \n".join(sobre))
    if fora:
        st.warning("⚠️ **Fora das ligações que você marcou:**  \n" + "  \n".join(fora))
    if not problemas and escolhidos:
        st.success(f"{len(escolhidos)} voo(s) marcado(s): nenhum choque de horário e todos dentro das suas ligações.")


def tela_simulador() -> None:
    from monitor.aeroportos import mesma_cidade
    cabecalho("🧮 Simular viagem", "Monte um roteiro de teste e guarde: nada aqui muda suas viagens nem os avisos.",
              "- **Clique num voo** para marcar (fica azul) e clique de novo para desmarcar.\n"
              "- Embaixo: as rotas na ordem, o valor total e se algum voo se sobrepõe.\n"
              "- O fundo colorido mostra onde você estaria. 💾 **Simulações salvas** guarda e reabre roteiros.")
    df = historico()
    if df.empty:
        sem_dados()
        return
    lista = viagens()
    nomes = nomes_unicos(lista)
    op, voos = dados_atuais(df, lista)
    if not op:
        sem_dados()
        return
    rotas_lig = {r.id: r for r in _rotas_obj(lista)}
    arquivo = _sim_ler()
    if not st.session_state.get("sim_carregado"):  # 1ª vez: volta a última simulação
        _sim_carregar(arquivo["atual"])
        st.session_state["sim_carregado"] = True
    marcados = [x for x in st.session_state.get("sim_marcados", [])
                if x.split("|")[0] in op and date.fromisoformat(x.split("|")[1]) in op[x.split("|")[0]]]

    # voo escolhido em cada marcação (padrão: o mais barato do dia)
    def opcoes_do_dia(r: str, d: date) -> list:
        return sorted(voos.get(r, {}).get(d) or [op[r][d]], key=lambda o: o.preco)

    pendentes = st.session_state.pop("sim_pendente_voos", {}) or {}
    escolhidos = []
    for x in marcados:
        r, d = x.split("|")[0], date.fromisoformat(x.split("|")[1])
        lista_o = opcoes_do_dia(r, d)
        if x in pendentes:  # voo escolhido numa simulação salva / no roteiro: acha o mesmo horário
            alvo = pendentes[x]
            st.session_state[f"sim_voo_{x}"] = next(
                (j for j, o in enumerate(lista_o) if o.partida and o.partida.isoformat() == alvo), 0)
        i = st.session_state.get(f"sim_voo_{x}", 0)
        escolhidos.append((x, r, d, lista_o, lista_o[min(i, len(lista_o) - 1)]))
    escolhidos.sort(key=lambda e: (e[4].partida or datetime.combine(e[2], datetime.min.time())))
    com_hora = [e[4] for e in escolhidos if e[4].partida and e[4].chegada]
    cen = Cenario(com_hora) if com_hora else None
    problemas_sel = problemas_da_simulacao(escolhidos, rotas_lig, nomes)
    from monitor.hospedagem import custos, noites, total_hospedagem, voos_por_pessoa
    cfg_h, precos_h = hospedagem_atual()
    escolhas_n = st.session_state.get("sim_noites", {})
    ns = noites(com_hora, cfg_h, escolhas_n) if (cfg_h and com_hora) else []
    cs_h = custos(ns, cfg_h, precos_h) if ns else []
    hosp, sem_preco_h = total_hospedagem(cs_h)

    c1, c2 = st.columns([4, 1], vertical_alignment="bottom")
    with c1:
        meses = sorted({(d.year, d.month) for dias in op.values() for d in dias})
        meses_sel = filtro_meses(meses, "sim_meses")
    with c2:
        if st.button("🗑️ Limpar seleção", use_container_width=True):
            _sim_carregar({})
            st.session_state["sim_limpa"] = False
            st.rerun()
    with st.expander("💾 Simulações salvas"):
        c1, c2 = st.columns([3, 1])
        nome_sim = c1.text_input("Nome para guardar a simulação atual", placeholder="Ex.: via Porto, volta 01/03")
        if c2.button("Guardar", disabled=not (nome_sim.strip() and marcados)):
            arquivo["salvas"][nome_sim.strip()] = {
                "marcados": marcados, "voos": {e[0]: e[4].partida.isoformat() for e in escolhidos if e[4].partida},
                "noites": escolhas_n, "hospedagem": round(hosp, 2),
                "reservas": [[c.reserva.grupo, c.reserva.entrada.isoformat(), c.reserva.saida.isoformat()] for c in cs_h],
                "total": round(sum(e[4].preco for e in escolhidos), 2), "quando": datetime.now().isoformat(timespec="minutes")}
            _sim_gravar(arquivo)
            acompanhar_salvas()
            st.toast(f"Guardada: {nome_sim.strip()}", icon="💾")
        if arquivo["salvas"]:
            nomes_s = list(arquivo["salvas"])
            def rotulo_salva(n: str) -> str:
                sv = arquivo["salvas"][n]
                hosp_s, falta_s = hospedagem_salva(sv, cfg_h, precos_h)
                voos_s = sv.get("total", 0)  # passagens de 1 pessoa
                if not cfg_h:
                    return f"{n} · voos {brl(voos_s)} (guardada em {sv.get('quando', '')[:16].replace('T', ' ')})"
                k = cfg_h.hospedes
                return (f"{n} · {brl(voos_s + hosp_s / k)} por pessoa · {brl(voos_s * k + hosp_s)} para {k}"
                        + (" (falta preço de hospedagem)" if falta_s else "")
                        + f" (guardada em {sv.get('quando', '')[:16].replace('T', ' ')})")
            esc = st.selectbox("Guardadas", nomes_s, format_func=rotulo_salva)
            b1, b2, _ = st.columns([1, 1, 3])
            if b1.button("Abrir"):
                _sim_carregar(arquivo["salvas"][esc])
                st.session_state["sim_limpa"] = True  # simulação salva: o calendário mostra só ela
                st.rerun()
            if b2.button("Apagar"):
                arquivo["salvas"].pop(esc, None)
                _sim_gravar(arquivo)
                acompanhar_salvas()
                st.rerun()
            st.caption("Voos: o total da hora em que foi guardada (ao abrir, os preços são os mais recentes). "
                       "Hospedagem: o preço mais recente das reservas dessa simulação (o GitHub atualiza a cada 12h, "
                       "depois de ☁️ Salvar e publicar).")
    # aviso na hora: logo acima do calendário, sem precisar rolar até o fim
    if escolhidos:
        if cfg_h and com_hora:
            mostrar_total_hospedagem(voos_por_pessoa([e[4] for e in escolhidos], adultos_por_viagem(lista)),
                                     hosp, sem_preco_h, cs_h, cfg_h, precos_h)
            mostrar_problemas(problemas_sel, escolhidos)
        else:
            c1, c2 = st.columns([1, 3])
            c1.metric("Total marcado", brl(sum(e[4].preco for e in escolhidos)))
            with c2:
                mostrar_problemas(problemas_sel, escolhidos)
    somente = visao_limpa("sim_limpa", marcados)
    html_cal = "".join(f"<h4>{MESES[m - 1].capitalize()} de {a}</h4>"
                       + calendario_html(a, m, op, list(op), cen, nomes, voos, rotas_lig, clicavel=True,
                                         problemas=problemas_sel,
                                         noites=noites_do_calendario(ns, cs_h, cfg_h) if ns else None,
                                         somente=somente, tema=tema_atual(), agora=datetime.now(timezone.utc))
                       for a, m in meses_da_visao(meses_sel, somente))
    novos, noite = calendario_clicavel(html_cal, marcados, "sim_cal")
    if noite:
        st.session_state["sim_noites"] = trocar_noite(escolhas_n, noite, ns)
        st.rerun()
    if sorted(novos) != sorted(marcados):
        st.session_state["sim_marcados"] = novos
        st.rerun()

    # guarda a simulação atual no Mac (volta igual quando você abrir o painel de novo)
    atual = {"marcados": marcados, "voos": {e[0]: e[4].partida.isoformat() for e in escolhidos if e[4].partida},
             "noites": escolhas_n}
    if atual != arquivo["atual"]:
        arquivo["atual"] = atual
        _sim_gravar(arquivo)

    st.subheader("Sua viagem simulada")
    if not escolhidos:
        st.info("Clique nos voos do calendário acima para montar a viagem.")
        return
    from monitor.roteiro import _intervalo_txt, encaixa
    total, anterior, problemas, fora_regra = 0.0, None, 0, 0
    feitos: list = []
    for x, r, d, lista_o, _ in escolhidos:
        with st.container(border=True):
            fmt = lambda o: (f"sai {o.partida:%d/%m %H:%M} · chega {o.chegada:%d/%m %H:%M} · " if o.partida and o.chegada else "") + \
                f"{brl(o.preco)} · {NOMES_FONTES.get(o.fonte, o.fonte)}" + \
                (f" · {o.escalas}" if o.escalas else "") + (f" ({o.vendedor})" if o.vendedor else "")
            st.markdown(f"✈️ **{lista_o[0].origem} → {lista_o[0].destino}** · {nomes.get(r, r)} · {d:%d/%m/%Y}")
            i = st.selectbox("Voo", range(len(lista_o)), format_func=lambda i: fmt(lista_o[i]), key=f"sim_voo_{x}",
                             help="Todos os voos guardados desse dia (o mais barato vem primeiro).")
            o = lista_o[i]
            if o.link:
                st.markdown(f"[abrir no site]({o.link})")
            if anterior and anterior.chegada and o.partida:
                horas = (o.partida - anterior.chegada).total_seconds() / 3600
                if horas < 0:
                    st.error(f"❌ Sobrepõe: sai {o.partida:%d/%m %H:%M}, antes de o voo anterior chegar "
                             f"({anterior.chegada:%d/%m %H:%M}).")
                    problemas += 1
                else:
                    tempo = f"{horas / 24:.1f} dias".replace(".", ",") if horas >= 24 else f"{horas:.0f}h"
                    st.caption(f"⏱️ {tempo} depois da chegada do voo anterior ({cidade_curta(anterior.destino)}).")
                    if horas < 3:
                        st.warning("Menos de 3h entre os voos: apertado, principalmente com bilhetes separados.")
                if not mesma_cidade(anterior.destino, o.origem):
                    if cidade_curta(anterior.destino) == cidade_curta(o.origem):
                        st.warning(f"O voo anterior chega no aeroporto {anterior.destino} e este sai de outro aeroporto, "
                                   f"{o.origem} ({cidade_curta(o.origem)}): conte o tempo de deslocamento entre eles.")
                    else:
                        st.warning(f"O voo anterior chega em {cidade_curta(anterior.destino)} e este sai de "
                                   f"{cidade_curta(o.origem)}: você precisa se deslocar entre as cidades.")
            # as ligações que você marcou nas viagens (🔗 "depois de qualquer uma destas")
            prob = problemas_sel.get((r, d))
            if prob and prob[0] == "ligacao":
                st.warning("⚠️ " + prob[1])
                fora_regra += 1
            total += o.preco
            anterior = o
            feitos.append(o)
    if cs_h:
        n = cfg_h.hospedes
        pp = voos_por_pessoa([e[4] for e in escolhidos], adultos_por_viagem(lista)) + hosp / n
        c1, c2 = st.columns(2)
        c1.metric("Total por pessoa", brl(pp), help="Passagens de 1 pessoa + a sua parte da hospedagem "
                  "(preços da última coleta; podem ter mudado).")
        c2.metric(f"Total para {n} pessoas", brl(pp * n))
    else:
        st.metric("Valor total", brl(total), help="Soma dos voos escolhidos (preços da última coleta; podem ter mudado).")
    if problemas:
        st.error(f"{problemas} voo(s) se sobrepõem. Troque a data ou o horário marcado em vermelho.")
    else:
        st.success("Nenhum voo se sobrepõe.")
    if fora_regra:
        st.warning(f"{fora_regra} trecho(s) fora das ligações que você marcou nas viagens (não é choque de horário): "
                   "o intervalo entre os voos é menor ou maior que o combinado (estadia mínima/máxima).")


CSS_CALENDARIO = """<style>
/* coluna "Meu roteiro" acompanha a rolagem */
div[data-testid="stColumn"]:has(.st-key-meu_roteiro){position:sticky;top:3.75rem;align-self:flex-start}
.st-key-meu_roteiro{max-height:calc(100vh - 5rem);overflow-y:auto}
.rs{white-space:nowrap}
</style>"""

AJUDA_CALENDARIO = """
- **Clique num voo** do calendário para pôr ou tirar do roteiro (azul = no roteiro).
- **★ verde** = o mais barato do dia entre as rotas para o mesmo destino, ou que saem da mesma origem.
- **❌ vermelho** = choque de horário. **⚠️ laranja** = fora das ligações que você marcou nas viagens.
- O **fundo colorido** mostra em que cidade você estaria em cada dia.
- **Minha rota** (embaixo) mostra só os voos escolhidos e as noites 🌙.
- Em **Meu roteiro** (à direita) você escolhe onde dorme em cada estadia e vê o total.
"""


def _hora_voo(o) -> str:
    if not (o.partida and o.chegada):
        return "sem horário"
    dias = (o.chegada.date() - o.partida.date()).days
    return f"{o.partida:%H:%M} → {o.chegada:%H:%M}" + (f" +{dias}" if dias else "")


def _filtro_viagens(ids: list[str], lista: list[dict]) -> list[str]:
    """Escolha das viagens no calendário, por grupo da viagem (Ida, Via Cabo Verde, Dentro da Europa, Volta).
    Guarda as DESMARCADAS: viagens novas entram marcadas sozinhas. Combinações podem ser guardadas com nome."""
    from collections import Counter

    from monitor.planejador import CATEGORIAS, categoria_da_viagem
    por_id = {v["id"]: v for v in lista}
    curto = {i: f"{por_id[i]['origem']}→{por_id[i]['destino']}" for i in ids}
    repetidos = Counter(curto.values())
    for i in ids:  # o Streamlit guarda a escolha pelo rótulo: rótulos repetidos não podem existir
        if repetidos[curto[i]] > 1:
            try:
                curto[i] += f" ({resumo_datas(por_id[i]['ida'])})"
            except Exception:  # noqa: BLE001
                curto[i] += f" · {i}"
    grupos: dict[str, list[str]] = defaultdict(list)
    for i in ids:
        grupos[categoria_da_viagem(por_id[i]["origem"], por_id[i]["destino"])].append(i)
    v = st.session_state.get("cal_filtro_v", 0)
    so = st.session_state.pop("cal_so", None)
    if so is not None:  # veio de outra aba ("ver no calendário"): mostra só estas viagens
        st.session_state["cal_fora"] = set(ids) - set(so)
        v = st.session_state["cal_filtro_v"] = v + 1
    fora = set(st.session_state.get("cal_fora", set())) & set(ids)
    for cat, membros in grupos.items():  # o clique mais recente nas pílulas já vale para a contagem
        marcadas = st.session_state.get(f"cal_pills_{cat}_{v}")
        if marcadas is not None:
            fora = (fora - set(membros)) | (set(membros) - set(marcadas))
    st.session_state["cal_fora"] = fora

    def aplicar(novo_fora: set) -> None:
        st.session_state["cal_fora"] = set(novo_fora)
        st.session_state["cal_filtro_v"] = v + 1  # pílulas novas, já com a escolha aplicada
        st.rerun()

    sel = [i for i in ids if i not in fora]
    with st.popover(f"🧭 Viagens ({len(sel)} de {len(ids)})", use_container_width=True):
        c1, c2 = st.columns(2)
        if c1.button("Marcar todas", key="cal_sel_todas", use_container_width=True):
            aplicar(set())
        if c2.button("Desmarcar todas", key="cal_sel_nenhuma", use_container_width=True):
            aplicar(set(ids))
        for cat in CATEGORIAS:
            membros = grupos.get(cat)
            if not membros:
                continue
            t, b1, b2 = st.columns([3, 1, 1], vertical_alignment="center")
            t.markdown(f"**{cat}**")
            if b1.button("todos", key=f"cal_cat_on_{cat}", type="tertiary"):
                aplicar(fora - set(membros))
            if b2.button("nenhum", key=f"cal_cat_off_{cat}", type="tertiary"):
                aplicar(fora | set(membros))
            st.pills(cat, membros, selection_mode="multi", default=[i for i in membros if i not in fora],
                     format_func=lambda i: curto[i], key=f"cal_pills_{cat}_{v}", label_visibility="collapsed")
        st.divider()
        arquivo = _sim_ler()
        salvos = arquivo.get("filtros") or {}
        c1, c2 = st.columns([3, 1], vertical_alignment="bottom")
        nome = c1.text_input("Guardar esta escolha como", placeholder="Ex.: Só Paris", key="cal_filtro_nome")
        if c2.button("💾", key="cal_filtro_guardar", help="Guardar", disabled=not nome.strip(), use_container_width=True):
            arquivo.setdefault("filtros", {})[nome.strip()] = sel
            _sim_gravar(arquivo)
            st.toast(f"Filtro guardado: {nome.strip()}", icon="💾")
            st.rerun()
        if salvos:
            esc = st.selectbox("Filtros guardados", list(salvos), key="cal_filtro_esc")
            c1, c2 = st.columns(2)
            if c1.button("Aplicar", key="cal_filtro_aplicar", use_container_width=True):
                aplicar(set(ids) - set(salvos[esc]))
            if c2.button("Apagar", key="cal_filtro_apagar", use_container_width=True):
                arquivo["filtros"].pop(esc, None)
                _sim_gravar(arquivo)
                st.rerun()
    return sel


def _estadias(ns: list, cs_h: list, cfg_h, escolhas_n: dict) -> None:
    """Uma linha por estadia (noites seguidas no mesmo lugar), com a escolha de onde dormir e o preço."""
    from monitor.hospedagem import blocos_de_noites
    opcoes = cfg_h.opcoes()
    tipos, rotulos = [t for t, _ in opcoes], dict(opcoes)
    por_entrada = {c.reserva.entrada: c for c in cs_h}

    def trocar(noites_alvo: list, tipo: str) -> None:
        esc = dict(escolhas_n)
        for n in noites_alvo:
            esc = trocar_noite(esc, {"data": n.data.isoformat(), "tipo": tipo}, ns)
        st.session_state["cal_noites"] = esc
        st.rerun()

    for bloco in blocos_de_noites(ns):
        n0 = bloco[0]
        periodo = (f"{n0.data:%d/%m} → {bloco[-1].data + timedelta(days=1):%d/%m} · "
                   f"{len(bloco)} noite{'s' if len(bloco) > 1 else ''} · {cidade_curta(n0.aeroporto)}")
        if n0.tipo == "aviao":
            st.caption(f"✈️ {periodo} · no avião")
            continue
        novo = st.selectbox(periodo, tipos, index=tipos.index(n0.tipo) if n0.tipo in tipos else 0,
                            format_func=lambda t: rotulos.get(t, t), key=f"est_{n0.data.isoformat()}_{n0.tipo}")
        if novo != n0.tipo:
            trocar(bloco, novo)
        c = por_entrada.get(n0.data) if n0.tipo.startswith("g:") else None
        if c:
            if c.total is not None:
                link = f" · [abrir]({c.link})" if c.link else ""
                texto = f"**{brl(c.total)}** · {c.nome[:32]}{link}"
                if c.segunda:
                    t2, n2, l2 = c.segunda
                    texto += f"  \n2ª opção: {brl(t2)} · {n2[:32]}" + (f" · [abrir]({l2})" if l2 else "")
                st.caption(texto)
            elif c.situacao == "indisponivel":
                st.caption("⚠️ nenhum dos seus links serve para essas datas")
            else:
                st.caption("⏳ preço ainda não buscado")
        if len(bloco) > 1:
            with st.popover("🌙 Trocar uma noite só", use_container_width=True):
                for n in bloco:
                    t = st.selectbox(f"Noite de {n.data:%d/%m}", tipos, index=tipos.index(n.tipo) if n.tipo in tipos else 0,
                                     format_func=lambda t: rotulos.get(t, t), key=f"noite_{n.data.isoformat()}_{n.tipo}")
                    if t != n.tipo:
                        trocar([n], t)


def _legenda_precos(faixas: list) -> str:
    """Legenda do Mapa de preços com a faixa em R$ de cada cor."""
    if not faixas:
        return ""
    nomes_f = {1: ["preço único"], 2: ["mais barato", "mais caro"], 3: ["mais barato", "médio", "mais caro"]}.get(
        len(faixas), ["mais barato", "barato", "médio", "mais caro"])
    itens = "".join(
        f'<span style="display:inline-flex;align-items:center;gap:6px;margin-right:16px;white-space:nowrap">'
        f'<span style="width:14px;height:14px;border-radius:4px;background:{cor_da_faixa(i, len(faixas), tema_atual() == 'escuro')};display:inline-block"></span>'
        f'{nomes_f[i]}: {brl(de)} – {brl(ate)}</span>' for i, (de, ate) in enumerate(faixas))
    return (f'<div style="font-size:.85rem;margin:-4px 0 6px">{itens}'
            '<span style="opacity:.75;white-space:nowrap">· menor preço de cada dia, entre as viagens e meses escolhidos · '
            'clique num dia para ver os voos</span></div>')


def _legenda_cidades(cores: dict[str, str]) -> str:
    """Legenda da faixa colorida no topo de cada dia: em que cidade você estaria."""
    itens = "".join(f'<span style="display:inline-flex;align-items:center;gap:6px;margin-right:14px;white-space:nowrap">'
                    f'<span style="width:18px;height:5px;border-radius:2px;background:{c};display:inline-block"></span>'
                    f'{html_esc(n)}</span>' for n, c in cores.items())
    return (f'<div style="font-size:.85rem;margin:0 0 4px">📍 {itens}'
            '<span style="opacity:.75;white-space:nowrap">faixa no topo do dia = onde você estaria</span></div>')


def _legenda_trechos() -> str:
    """Legenda da visão "Todos os voos": a cor compara cada trecho com ele mesmo nos outros dias."""
    nomes_f = ["dia mais barato do trecho", "barato", "médio", "mais caro"]
    itens = "".join(
        f'<span style="display:inline-flex;align-items:center;gap:6px;margin-right:14px;white-space:nowrap">'
        f'<span style="width:14px;height:14px;border-radius:4px;background:{c};display:inline-block"></span>{n}</span>'
        for c, n in zip(CORES_PRECO_ESCURO if tema_atual() == "escuro" else CORES_PRECO, nomes_f))
    return (f'<div style="font-size:.85rem;margin:-4px 0 6px">{itens}'
            '<span style="white-space:nowrap">🔵 no roteiro · ❌ choque · ⚠️ fora das ligações</span><br>'
            '<span style="opacity:.75">Valores em R$ sem centavos. A cor compara cada trecho com ele mesmo nos outros dias (ex.: o OPO→ORY verde é o '
            'dia mais barato do OPO→ORY). Passe o mouse num voo para ver horário e preço exato; clique para pôr ou tirar '
            'do roteiro; clique no número do dia para ver todos os horários.</span></div>')


def _escalas_curtas(texto: str) -> str:
    """"1 escala(s) sem aeroporto/tempo informado" → "1 escala"; "MXP 115min" → "1 escala: MXP (1h55)"."""
    if not texto:
        return "direto"
    m = re.match(r"(\d+) escala", texto)
    if m:
        n = int(m[1])
        return "direto" if n == 0 else f"{n} escala{'s' if n > 1 else ''}"
    partes = [p.strip() for p in texto.split(";") if p.strip()]
    return f"{len(partes)} escala{'s' if len(partes) > 1 else ''}: {fmt_conexoes('; '.join(partes))}"


def _historico_do_trecho(o) -> None:
    """Na janela do dia: o que o histórico diz desta busca (mesmo trecho e data). Só dados reais."""
    df = historico()
    if df.empty or not o.chave:
        return
    b = df[df["chave"] == o.chave]
    if b.empty:
        return
    r = resumo_do_historico(list(zip(b["coleta"], b["preco"])), o.preco)
    if not r.get("n"):
        return
    selo = f" · :green-badge[{r['selo']}]" if r.get("selo") else ""
    st.caption(f"📉 menor já visto **{brl(r['minimo'])}** ({r['minimo_quando']:%d/%m}) · média dos últimos "
               f"{r['dias_media']} dias {brl(r['media'])} · {r['n']} leituras desde {r['desde']:%d/%m}{selo}")
    if r["n"] >= 6:
        dia_a_dia = b.assign(dia=b["coleta"].dt.normalize()).groupby("dia", as_index=False)["preco"].min()
        if len(dia_a_dia) >= 2:
            grafico = alt.Chart(dia_a_dia).mark_line(point=True).encode(
                x=alt.X("dia:T", title=None, axis=alt.Axis(format="%d/%m", labelAngle=0, tickCount="day")),
                y=alt.Y("preco:Q", title=None, scale=alt.Scale(zero=False), axis=alt.Axis(format=",.0f", tickCount=3)),
                tooltip=[alt.Tooltip("dia:T", title="Dia", format="%d/%m"),
                         alt.Tooltip("preco:Q", title="Menor do dia (R$)", format=",.2f")]).properties(height=90)
            st.altair_chart(grafico, use_container_width=True)


@st.dialog("✈️ Voos do dia", width="large")
def _janela_dia(dia: date, sel: list[str], op: dict, voos: dict, nomes: dict, marcados: list[str],
                preferidos: dict) -> None:
    """Todos os voos guardados de um dia, por trecho, do mais barato ao mais caro, com Adicionar/Remover."""
    st.markdown(f"#### {DIAS[dia.weekday()]} {dia:%d/%m/%Y}")
    trechos = sorted((r for r in sel if dia in op.get(r, {})), key=lambda r: op[r][dia].preco)
    if not trechos:
        st.info("Nenhum voo guardado neste dia para as viagens escolhidas.")
    for r in trechos:
        x = f"{r}|{dia.isoformat()}"
        lista_o = sorted(voos.get(r, {}).get(dia) or [op[r][dia]], key=lambda o: o.preco)
        no_rot = x in marcados
        escolhido = preferidos.get(x)
        trecho = f"{lista_o[0].origem}→{lista_o[0].destino}"
        nome = nomes.get(r, r)
        st.markdown(f"**{trecho}**" + ("" if nome.replace(" ", "") == trecho else f" · {nome}")
                    + f" · {len(lista_o)} voo{'s' if len(lista_o) > 1 else ''}")
        _historico_do_trecho(op[r][dia])
        if st.button("📈 Ver o gráfico deste trecho", key=f"dia_gr_{r}", type="tertiary"):
            ir_para_grafico(r)
        for i, o in enumerate(lista_o):
            este = no_rot and ((o.partida is not None and o.partida.isoformat() == escolhido)
                               or (not escolhido and i == 0))
            c1, c2 = st.columns([5, 2], vertical_alignment="center")
            h = horas_desde(o.coleta, datetime.now(timezone.utc))
            c1.markdown(f"{'✈️ ' if este else ''}<span class='rs'>**{brl(o.preco)}**</span> · {_hora_voo(o)} · "
                        f"{_escalas_curtas(o.escalas)}" + (f" · {o.companhia}" if o.companhia else "")
                        + f" · {NOMES_FONTES.get(o.fonte, o.fonte)}"
                        + (f" · <span style='opacity:.7'>buscado {ha_quanto(h)}</span>" if h is not None else ""),
                        unsafe_allow_html=True)
            rotulo_b = "Remover" if este else ("Trocar para este" if no_rot else "➕ Adicionar")
            if c2.button(rotulo_b, key=f"dia_{x}_{i}", use_container_width=True, type="tertiary" if este else "secondary"):
                marc = list(st.session_state.get("cal_marcados", []))
                pref = dict(st.session_state.get("cal_voos", {}))
                if este:
                    marc = [m for m in marc if m != x]
                    pref.pop(x, None)
                else:
                    if x not in marc:
                        marc.append(x)
                    if o.partida:
                        pref[x] = o.partida.isoformat()
                st.session_state["cal_marcados"] = marc
                st.session_state["cal_voos"] = pref
                st.rerun()
        st.divider()


AVISO_ESCALA = ("Escala por conta própria em {via}: são bilhetes separados. Se o 1º voo atrasar, a companhia do 2º "
                "não tem obrigação de ajudar; pode ser preciso pegar e despachar a mala de novo e cumprir as regras "
                "de entrada daquele país.")


def _planejador(lista: list[dict], voos: dict) -> None:
    """Lugares em ordem (país, cidade ou aeroporto) → as combinações mais baratas com os voos já buscados."""
    from monitor.planejador import Parada, escalas_por_conta, lugares, planejar
    ativas = [v for v in lista if v.get("ativa", True)]
    rot_lug = lugares({v["origem"] for v in ativas} | {v["destino"] for v in ativas})
    opcoes_l = list(rot_lug)
    if "plan_paradas" not in st.session_state:
        st.session_state["plan_paradas"] = [{"id": i, "lugar": None, "tipo": "ficar", "nmin": None, "nmax": None}
                                            for i in range(3)]
        st.session_state["plan_prox_id"] = 3
    paradas = st.session_state["plan_paradas"]
    st.caption("Na ordem da viagem: o 1º lugar é de onde você sai e o último é onde termina. Pode ser um **país** "
               "(todas as portas de entrada, ex.: Portugal = LIS e OPO), uma cidade ou um aeroporto. **Noites em branco "
               "= livre**: o planejador escolhe os dias mais baratos. Usa só os trechos que o monitor busca.")
    for i, p in enumerate(paradas):
        k, primeiro, ultimo = p["id"], i == 0, i == len(paradas) - 1
        c = st.columns([0.35, 3, 1.9, 0.9, 0.9, 0.45], vertical_alignment="bottom")
        c[0].markdown(f"**{i + 1}.**")
        p["lugar"] = c[1].selectbox("Sai de" if primeiro else ("Termina em" if ultimo else "Vai para"), opcoes_l,
                                    index=opcoes_l.index(p["lugar"]) if p["lugar"] in opcoes_l else None,
                                    placeholder="País, cidade ou aeroporto", key=f"plan_lugar_{k}")
        if not (primeiro or ultimo):
            p["tipo"] = c[2].segmented_control("Neste lugar", ["ficar", "escala"], default=p["tipo"], key=f"plan_tipo_{k}",
                                               format_func=lambda t: "🛏️ Ficar" if t == "ficar" else "🔁 Só escala") or "ficar"
            if p["tipo"] == "ficar":
                p["nmin"] = c[3].number_input("Noites, de", 0, 90, value=p["nmin"], placeholder="livre", key=f"plan_nmin_{k}")
                p["nmax"] = c[4].number_input("até", 0, 90, value=p["nmax"], placeholder="livre", key=f"plan_nmax_{k}")
            if c[5].button("", icon=":material/close:", key=f"plan_tirar_{k}", help="Tirar este lugar", type="tertiary"):
                st.session_state["plan_paradas"] = [x for x in paradas if x["id"] != k]
                st.rerun()
    b1, b2, b3 = st.columns([1.2, 2.2, 1.6], vertical_alignment="center")
    if b1.button("➕ Adicionar lugar", key="plan_mais", use_container_width=True):
        novo = {"id": st.session_state["plan_prox_id"], "lugar": None, "tipo": "ficar", "nmin": None, "nmax": None}
        st.session_state["plan_prox_id"] += 1
        paradas.insert(len(paradas) - 1, novo)
        st.rerun()
    com_escala = b2.toggle("Testar escalas por conta própria", value=True, key="plan_escala",
                           help="Também combina dois voos monitorados com escala num lugar que não está na sua lista "
                                "(ex.: Recife → Cabo Verde → Lisboa). São bilhetes separados.")
    if b3.button("🔎 Procurar combinações", key="plan_buscar", use_container_width=True):
        faltando = [i + 1 for i, p in enumerate(paradas) if not p["lugar"]]
        if faltando or len(paradas) < 2:
            st.warning("Escolha o lugar de cada linha" + (f" (falta: {', '.join(map(str, faltando))})." if faltando else "."))
        else:
            ps = [Parada(p["lugar"], rot_lug[p["lugar"]], p["nmin"] if p["tipo"] == "ficar" else None,
                         p["nmax"] if p["tipo"] == "ficar" else None, p["tipo"] == "escala") for p in paradas]
            with st.spinner("Procurando as combinações mais baratas…"):
                st.session_state["plan_resultado"] = planejar(ps, voos, limite=5, com_escala=com_escala)
            st.session_state["plan_buscou"] = True
    resultado = st.session_state.get("plan_resultado") or []
    if st.session_state.get("plan_buscou") and not resultado:
        st.info("Nenhuma combinação encontrada com os voos que o monitor tem. Tente deixar as noites livres, "
                "trocar um aeroporto por um país, ou cadastrar o trecho que falta em Minhas viagens.")
    for n, plano in enumerate(resultado, 1):
        with st.container(border=True):
            c1, c2 = st.columns([4, 1.3], vertical_alignment="center")
            c1.markdown(f"**{n}º · <span class='rs'>{brl(plano.total)}</span>** por pessoa, só as passagens",
                        unsafe_allow_html=True)
            if c2.button("📅 Usar no calendário", key=f"plan_usar_{n}", use_container_width=True):
                st.session_state["cal_marcados"] = [f"{o.rota_id}|{o.data.isoformat()}" for o in plano.voos]
                st.session_state["cal_voos"] = {f"{o.rota_id}|{o.data.isoformat()}": o.partida.isoformat()
                                                for o in plano.voos}
                st.session_state["cal_noites"] = {}
                st.toast("Roteiro levado para o calendário: veja em Meu roteiro e Minha rota.", icon="📅")
                st.rerun()
            linhas = []
            for t in plano.trechos:
                for o in t.voos:
                    linhas.append(f"- **{o.partida:%d/%m}** · {o.origem}→{o.destino} · {_hora_voo(o)} · "
                                  f"<span class='rs'>{brl(o.preco)}</span>")
            st.markdown("\n".join(linhas), unsafe_allow_html=True)
            for via in escalas_por_conta(plano):
                st.caption("⚠️ " + AVISO_ESCALA.format(via=f"{via} ({cidade_curta(via)})"))


def tela_calendario() -> None:
    from monitor.hospedagem import custos, noites, total_hospedagem, total_roteiro, voos_por_pessoa
    from monitor.roteiro import combinar
    st.markdown(CSS_CALENDARIO, unsafe_allow_html=True)
    cabecalho("📅 Calendário e roteiros", "Todas as passagens por dia, o planejador de viagem e o seu roteiro com o total.",
              AJUDA_CALENDARIO)
    df = historico()
    if df.empty:
        sem_dados()
        return
    lista = viagens()
    nomes = nomes_unicos(lista)
    op, voos = dados_atuais(df, lista)
    rotas = [r for r in _rotas_obj(lista) if r.ativa]
    rotas_lig = {r.id: r for r in rotas}
    ids = [v["id"] for v in lista if v["id"] in op]
    if not ids:
        sem_dados()
        return
    cfg_h, precos_h = hospedagem_atual()

    # a ordem na tela: planejador → filtros → calendário + "Meu roteiro" → modo antigo e avisos de ligações
    topo = st.container()
    barra = st.container()
    # "Todos os voos" precisa de mais largura para caber cada voo numa linha
    col_cal, col_rot = st.columns([3.3, 1] if st.session_state.get("cal_modo", "todos") == "todos" else [7, 3],
                                  gap="medium")
    mais = st.container()

    with topo:
        with st.expander("🧭 Planejar viagem: escolha os lugares em ordem e veja as combinações mais baratas",
                         expanded=bool(st.session_state.get("plan_resultado"))):
            _planejador(lista, voos)

    # modo antigo (por trechos): calculado antes do roteiro, porque o escolhido nele é o ponto de partida
    cen = None
    with mais:
        with st.expander("🧩 Montar por trechos (modo antigo): escolha os trechos e o intervalo entre eles"):
            so_ida = [i for i in ids if any(o.volta is None for o in op[i].values())]
            trechos = st.multiselect("Trechos, na ordem da viagem", so_ida, placeholder="Escolha 2 ou mais",
                                     format_func=lambda i: nomes.get(i, i))
            if len(trechos) >= 2:
                intervalos = []
                for a, b in zip(trechos, trechos[1:]):
                    st.markdown(f"**Entre {nomes.get(a, a)} e {nomes.get(b, b)}**")
                    intervalos.append(campo_intervalo(f"man_{a}_{b}", 3, None))
                pernas = [[o for d in voos.get(t, {}).values() for o in d if o.partida and o.chegada and o.volta is None]
                          for t in trechos]
                cs_m = combinar(pernas, intervalos, limite=10)
                if not cs_m:
                    st.warning("Nenhuma combinação respeita esses intervalos.")
                else:
                    cen = _escolher_cenario(cs_m, "cen_man")
                    _mostrar_cenario(cen, nomes)
        lig_ruins = ligacoes_impossiveis(rotas, voos, nomes)
        if lig_ruins:
            with st.expander(f"⚠️ Ligações que nunca encaixam ({len(lig_ruins)})"):
                for p in lig_ruins:
                    st.markdown(f"- {p}")
                st.caption("Corrija em Minhas viagens (✏️ → 🔗). É só um aviso: os voos continuam no calendário.")

    # roteiro editável: começa com o escolhido à mão (ou vazio); você marca e desmarca voos no calendário
    sugeridos = [f"{o.rota_id}|{o.data.isoformat()}" for o in cen.trechos] if cen else []
    assinatura = tuple(f"{o.rota_id}|{o.data.isoformat()}|{o.partida.isoformat()}" for o in cen.trechos) if cen else ()
    guardado = _sim_ler().get("calendario") or {}
    if "cal_assinatura" not in st.session_state and guardado.get("marcados"):
        # página recarregada: volta como você deixou (o "↩️ Voltar" desfaz)
        st.session_state["cal_assinatura"] = assinatura
        st.session_state["cal_marcados"] = list(guardado["marcados"])
        st.session_state["cal_voos"] = dict(guardado.get("voos") or {})
        st.session_state["cal_noites"] = dict(guardado.get("noites") or {})
    if st.session_state.get("cal_assinatura") != assinatura:
        st.session_state["cal_assinatura"] = assinatura
        st.session_state["cal_marcados"] = list(sugeridos)
        st.session_state["cal_voos"] = {f"{o.rota_id}|{o.data.isoformat()}": o.partida.isoformat()
                                        for o in cen.trechos} if cen else {}
        st.session_state["cal_noites"] = {}
    marcados = [x for x in st.session_state.get("cal_marcados", [])
                if x.split("|")[0] in op and date.fromisoformat(x.split("|")[1]) in op[x.split("|")[0]]]
    preferidos = st.session_state.get("cal_voos", {})
    escolhidos = []
    for x in marcados:
        r, d = x.split("|")[0], date.fromisoformat(x.split("|")[1])
        lista_o = sorted(voos.get(r, {}).get(d) or [op[r][d]], key=lambda o: o.preco)
        o = next((o for o in lista_o if o.partida and o.partida.isoformat() == preferidos.get(x)), lista_o[0])
        escolhidos.append((x, r, d, lista_o, o))
    escolhidos.sort(key=lambda e: (e[4].partida or datetime.combine(e[2], datetime.min.time())))
    com_hora = [e[4] for e in escolhidos if e[4].partida and e[4].chegada]
    cen_ed = Cenario(com_hora) if com_hora else None
    problemas = problemas_da_simulacao(escolhidos, rotas_lig, nomes)
    escolhas_n = st.session_state.get("cal_noites", {})
    ns = noites(com_hora, cfg_h, escolhas_n) if (cfg_h and com_hora) else []
    cs_h = custos(ns, cfg_h, precos_h) if ns else []
    hosp, sem_preco_h = total_hospedagem(cs_h)
    marcas_noite = resumo_das_noites(ns, cs_h, cfg_h) if ns else None
    alterado = sorted(marcados) != sorted(sugeridos) or bool(escolhas_n)
    estado = {"marcados": marcados, "voos": {e[0]: e[4].partida.isoformat() for e in escolhidos if e[4].partida},
              "noites": escolhas_n} if alterado else {}
    arq_sim = _sim_ler()
    if (arq_sim.get("calendario") or {}) != estado:
        arq_sim["calendario"] = estado
        _sim_gravar(arq_sim)

    def novos_marcados(novos: list[str]) -> None:
        if sorted(novos) != sorted(marcados):
            st.session_state["cal_marcados"] = novos
            st.rerun()

    # ---- barra de filtros
    with barra:
        f1, f2, f3, f4 = st.columns([2, 3.2, 2.6, 1.4], vertical_alignment="bottom")
        with f1:
            sel = _filtro_viagens(ids, lista)
        meses = sorted({(d.year, d.month) for r in sel for d in op[r]} |
                       ({(o.partida.year, o.partida.month) for o in cen_ed.trechos} if cen_ed else set()))
        with f2:
            meses_sel = filtro_meses(meses, "cal_meses") if meses else []
        with f3:
            modo = st.segmented_control(
                "Visão", ["todos", "mapa", "detalhado"], default="todos", key="cal_modo",
                format_func=lambda m: {"todos": "📋 Todos os voos", "mapa": "🗺️ Mapa", "detalhado": "🔎 3 por dia"}[m],
                help="Todos os voos: cada voo do dia numa linha, para comparar os dias de uma vez. Mapa: só o menor "
                     "preço de cada dia, com cores. 3 por dia: com horários, até 3 voos por dia. Em todos, clique "
                     "num dia (ou em +N voos) para ver a lista completa com horários.") or "todos"
        with f4:
            somente = visao_limpa("cal_limpa", marcados)
        if somente and modo == "mapa":
            modo = "todos"  # na visão limpa aparecem só os voos escolhidos
        faixas = []
        if modo == "mapa":
            dias_vis = {d: o for d, o in menores_do_dia(op, sel).items() if (d.year, d.month) in set(meses_sel)}
            faixas = faixas_de_preco([o.preco for o in dias_vis.values()])
            st.markdown(_legenda_precos(faixas), unsafe_allow_html=True)
        elif modo == "todos":
            st.markdown(_legenda_trechos(), unsafe_allow_html=True)
        else:
            st.caption("★ verde = mais barato do dia · 🔵 azul = no roteiro · ❌ vermelho = choque de horário · "
                       "⚠️ laranja = fora das ligações · +N voos = abre todos os voos do dia")

    # ---- calendário de todas as passagens + calendário da rota
    with col_cal:
        if cen_ed:
            _, cids = locais_do_roteiro(cen_ed)
            st.markdown(_legenda_cidades(cores_das_cidades(cids, tema_atual() == "escuro")), unsafe_allow_html=True)
        if not meses and not somente:
            st.info("Escolha ao menos uma viagem em 🧭 Viagens.")
        else:
            html_cal = "".join(f"<h4>{MESES[m - 1].capitalize()} de {a}</h4>"
                               + calendario_html(a, m, op, ids if somente else sel, cen_ed, nomes, voos, rotas_lig,
                                                 clicavel=True, problemas=problemas, somente=somente, modo=modo,
                                                 max_por_dia=3 if modo == "detalhado" else None, faixas=faixas,
                                                 tema=tema_atual(), agora=datetime.now(timezone.utc),
                                                 noites_resumo=marcas_noite)
                               for a, m in meses_da_visao(meses_sel, somente))
            novos, _ = calendario_clicavel(html_cal, marcados, "cal_clicavel")
            novos_marcados(novos)
            dia = st.session_state.pop("cal_clicavel_dia", None)
            if dia:
                _janela_dia(date.fromisoformat(dia), ids if somente else sel, op, voos, nomes, marcados,
                            st.session_state.get("cal_voos", {}))
        st.subheader("🗺️ Minha rota", help="Só os voos escolhidos, as cidades e onde você dorme (🌙). "
                                            "Clique num voo para tirá-lo.")
        if not marcados:
            st.info("Clique nos voos do calendário acima para montar a sua rota.")
        else:
            rota = {(x.split("|")[0], date.fromisoformat(x.split("|")[1])) for x in marcados}
            html_rota = "".join(f"<h4>{MESES[m - 1].capitalize()} de {a}</h4>"
                                + calendario_html(a, m, op, ids, cen_ed, nomes, voos, rotas_lig, clicavel=True,
                                                  problemas=problemas, somente=rota, tema=tema_atual(),
                                                  agora=datetime.now(timezone.utc), noites_resumo=marcas_noite)
                                for a, m in meses_da_visao([], rota))
            novos, _ = calendario_clicavel(html_rota, marcados, "cal_rota")
            novos_marcados(novos)
            if cfg_h and ns:
                st.subheader("🏨 Calendário de hospedagem",
                             help="Onde você dorme em cada noite da rota, com o preço e o link. Troque na lista da "
                                  "noite: o total, o Meu roteiro e os outros calendários acompanham. Noites seguidas "
                                  "no mesmo lugar viram uma reserva só.")
                html_h = "".join(f"<h4>{MESES[m - 1].capitalize()} de {a}</h4>"
                                 + calendario_html(a, m, op, [], cen_ed, nomes, voos, rotas_lig, clicavel=True,
                                                   noites=noites_do_calendario(ns, cs_h, cfg_h), tema=tema_atual())
                                 for a, m in meses_da_visao([], rota))
                _, noite = calendario_clicavel(html_h, marcados, "cal_hosp")
                if noite:
                    st.session_state["cal_noites"] = trocar_noite(escolhas_n, noite, ns)
                    st.rerun()

    # ---- Meu roteiro
    with col_rot, st.container(key="meu_roteiro", border=True):
        st.subheader("🧳 Meu roteiro")
        if not escolhidos:
            st.caption("Nenhum voo escolhido ainda. Clique num voo do calendário.")
        for x, _r, d, _l, o in escolhidos:
            t, b = st.columns([5, 1], vertical_alignment="center", gap="small")
            marca = {"sobrepoe": "❌ ", "ligacao": "⚠️ "}.get((problemas.get((o.rota_id, d)) or ("",))[0], "")
            h = horas_desde(o.coleta, datetime.now(timezone.utc))
            idade = f" · <span style='opacity:{.55 if h and h > 24 else .8}'>buscado {ha_quanto(h)}</span>" if h is not None else ""
            t.markdown(f"{marca}**{d:%d/%m}** · {o.origem}→{o.destino} · <span class='rs'>**{brl(o.preco)}**</span>"
                       f"<br><small>{_hora_voo(o)}{idade}</small>", unsafe_allow_html=True)
            if b.button("", icon=":material/close:", key=f"cal_tirar_{x}", help="Tirar do roteiro", type="tertiary"):
                st.session_state["cal_marcados"] = [m for m in marcados if m != x]
                st.rerun()
        if problemas:
            mostrar_problemas(problemas, escolhidos)
        if cfg_h and ns:
            st.markdown("**🏨 Estadias**")
            _estadias(ns, cs_h, cfg_h, escolhas_n)

        if escolhidos:
            st.divider()
            hospedes = cfg_h.hospedes if cfg_h else 1
            opcoes_p = sorted({1, max(hospedes, 2)})
            pessoas = st.segmented_control("Total para", opcoes_p, default=1, key="cal_pessoas",
                                           format_func=lambda p: "👤 1 pessoa" if p == 1 else f"👥 {p} pessoas") or 1
            voos_pp = voos_por_pessoa([e[4] for e in escolhidos], adultos_por_viagem(lista))
            tot = total_roteiro(voos_pp, hosp, hospedes, pessoas)
            st.metric("Total", brl(tot["total"]),
                      help="Passagens: o preço buscado é por pessoa (para 2, multiplicado por 2; se restar só 1 lugar "
                           "naquele preço, o 2º pode sair mais caro). Hospedagem: a opção mais barata dos seus links, "
                           f"cobrada pelas {hospedes} pessoas e dividida por pessoa.")
            if not cfg_h:
                hosp_txt = ""
            elif sem_preco_h and not hosp:
                hosp_txt = " + 🏠 Hospedagem: a buscar"
            elif sem_preco_h:
                hosp_txt = f" + 🏠 Hospedagem {brl(tot['hospedagem'])} + {sem_preco_h} a buscar"
            else:
                hosp_txt = f" + 🏠 Hospedagem {brl(tot['hospedagem'])}"
            st.caption(f"✈️ Voos {brl(tot['voos'])}{hosp_txt}")
            if cfg_h and cs_h:
                buscar_hospedagem_faltando(sem_preco_h, cs_h, cfg_h, precos_h)

        st.divider()
        nome_g = st.text_input("Nome para guardar", placeholder="Ex.: via Paris, volta 01/03", key="cal_nome")
        b1 = b2 = b3 = st  # um embaixo do outro: a coluna é estreita
        if b1.button("💾 Guardar", disabled=not (nome_g.strip() and marcados), key="cal_guardar",
                     use_container_width=True, help="Guarda em Simular viagem → Simulações salvas"):
            arquivo = _sim_ler()
            arquivo["salvas"][nome_g.strip()] = {
                "marcados": marcados, "voos": {e[0]: e[4].partida.isoformat() for e in escolhidos if e[4].partida},
                "noites": escolhas_n, "hospedagem": round(hosp, 2),
                "reservas": [[c.reserva.grupo, c.reserva.entrada.isoformat(), c.reserva.saida.isoformat()] for c in cs_h],
                "total": round(sum(e[4].preco for e in escolhidos), 2),
                "quando": datetime.now().isoformat(timespec="minutes")}
            _sim_gravar(arquivo)
            acompanhar_salvas()
            st.toast(f"Guardado: {nome_g.strip()} (em Simular viagem → Simulações salvas)", icon="💾")
        if b2.button("↩️ Voltar", key="cal_voltar", disabled=not alterado, use_container_width=True,
                     help="Desfaz as suas mudanças (volta ao roteiro montado à mão, ou ao início)"):
            st.session_state["cal_assinatura"] = None
            st.rerun()
        if b3.button("🧮 Detalhar", key="cal_detalhar", disabled=not marcados, use_container_width=True,
                     help="Abre no simulador para escolher o horário de cada voo"):
            _sim_carregar({"marcados": marcados, "noites": escolhas_n,
                           "voos": {e[0]: e[4].partida.isoformat() for e in escolhidos if e[4].partida}})
            st.session_state["sim_carregado"] = True
            st.switch_page(PAGINAS["simulador"])


def campo_intervalo(chave: str, min_h: float, max_h: float | None) -> tuple[float, float | None]:
    """Intervalo mínimo (e máximo opcional) em horas ou dias. Devolve (mín, máx) em horas."""
    def em_dias(h: float) -> bool:
        return h >= 24 and h % 24 == 0
    c1, c2, c3, c4 = st.columns([2, 1, 2, 1])
    vmin = c1.number_input("No mínimo", 0, 9999, _limitar(min_h // 24 if em_dias(min_h) else min_h, 0, 9999), key=chave + "_min")
    umin = c2.radio("em", ["horas", "dias"], index=1 if em_dias(min_h) else 0, key=chave + "_umin", horizontal=False)
    vmax = c3.number_input("No máximo (0 = sem limite)", 0, 9999,
                           _limitar((max_h // 24 if em_dias(max_h) else max_h) if max_h else 0, 0, 9999), key=chave + "_max",
                           help="Em dias, contam dias completos: \"até 2 dias\" aceita até 2 dias e 23h. Em horas, é exato.")
    umax = c4.radio("em ", ["horas", "dias"], index=1 if (max_h and em_dias(max_h)) else 0, key=chave + "_umax",
                    horizontal=False)
    mn = float(vmin) * (24 if umin == "dias" else 1)
    mx = float(vmax) * (24 if umax == "dias" else 1) if vmax else None
    if mx is not None and mx < mn:
        st.warning("O máximo está menor que o mínimo.")
    return mn, mx


def tela_historico() -> None:
    cabecalho("📈 Preços ao longo do tempo", "Como o preço de cada viagem e data mudou a cada coleta do monitor.",
              "- Escolha a viagem e as datas; o gráfico mostra cada leitura por fonte.\n"
              "- A linha tracejada é o seu preço de aviso.\n"
              "- Embaixo, todas as datas da viagem com o menor preço de cada uma.")
    df = historico()
    if df.empty:
        sem_dados()
        return
    nomes = nomes_por_id()
    ids = sorted(df["rota_id"].unique(), key=lambda i: nomes.get(i, i))
    pedido = st.session_state.pop("hist_viagem", None)
    if pedido in ids:  # veio de outra aba ("ver gráfico")
        st.session_state["hist_sel"] = pedido
    sel = st.selectbox("Viagem", ids, format_func=lambda i: nomes.get(i, i), key="hist_sel")
    d = df[df["rota_id"] == sel].copy()
    d["busca"] = d.apply(descricao_busca, axis=1)

    resumo = (d.sort_values("preco").groupby("chave", as_index=False)
              .agg(busca=("busca", "first"), menor=("preco", "first"), fonte=("fonte", "first"),
                   quando=("coleta", "first"), leituras=("preco", "size")))
    chaves = resumo.sort_values("menor")["chave"].tolist()
    chave = st.selectbox("Datas", chaves, format_func=lambda c: resumo.set_index("chave").at[c, "busca"],
                         help="Já vem escolhida a combinação de datas com o menor preço.")
    b = d[d["chave"] == chave].sort_values("coleta")
    melhor = b.loc[b["preco"].idxmin()]
    ultima = b[b["coleta"] == b["coleta"].max()]
    alvo = next((float(v["preco_alvo"]) for v in viagens() if v["id"] == sel and v.get("preco_alvo")), None)

    c1, c2, c3 = st.columns(3)
    c1.metric("Menor preço já visto", brl(melhor["preco"]),
              help=f"{NOMES_FONTES.get(melhor['fonte'], melhor['fonte'])}, em {melhor['coleta']:%d/%m %H:%M}")
    c1.caption(f"{NOMES_FONTES.get(melhor['fonte'], melhor['fonte'])} · {melhor['coleta']:%d/%m/%Y %H:%M}")
    c2.metric("Último preço coletado", brl(ultima["preco"].min()))
    c2.caption(f"{ultima['coleta'].max():%d/%m/%Y %H:%M}")
    c3.metric("Seu preço de aviso", brl(alvo) if alvo else "—")

    tooltip = [alt.Tooltip("coleta:T", title="Coleta", format="%d/%m %H:%M"),
               alt.Tooltip("preco:Q", title="Preço (R$)", format=",.2f"),
               alt.Tooltip("fonte:N", title="Fonte"), alt.Tooltip("companhia:N", title="Cia")]
    linhas = alt.Chart(b).mark_line(point=True).encode(
        x=alt.X("coleta:T", title="Data da coleta", axis=alt.Axis(format="%d/%m")),
        y=alt.Y("preco:Q", title="Preço (R$)", scale=alt.Scale(zero=False)),
        color=alt.Color("fonte:N", title="Fonte"), tooltip=tooltip)
    grafico = linhas
    if alvo:
        grafico += alt.Chart(pd.DataFrame({"y": [alvo]})).mark_rule(
            strokeDash=[6, 4], color="#d62728").encode(y="y:Q")
    st.altair_chart(grafico, use_container_width=True)
    if alvo:
        st.caption("Linha vermelha tracejada = seu preço de aviso.")

    st.markdown("**Todas as datas desta viagem** (menor preço de cada uma)")
    st.dataframe(
        resumo.sort_values("menor").assign(fonte=lambda x: x["fonte"].map(lambda f: NOMES_FONTES.get(f, f)),
                                           menor=lambda x: x["menor"].map(brl))
        [["busca", "menor", "fonte", "quando", "leituras"]],
        hide_index=True, use_container_width=True,
        column_config={"busca": "Datas", "menor": "Menor preço",
                       "fonte": "Fonte", "quando": st.column_config.DatetimeColumn("Quando", format="DD/MM HH:mm"),
                       "leituras": "Nº de leituras"})


def tela_analise() -> None:
    cabecalho("🗓️ Melhor dia e horário", "Em que dia da semana e horário o monitor costuma achar preços mais baixos que o normal.",
              "- Compara cada leitura com a média daquela mesma busca.\n"
              "- Precisa de algumas semanas de coletas para ficar confiável.")
    df = historico()
    if df.empty:
        sem_dados()
        return
    nomes = nomes_por_id()
    c1, c2 = st.columns(2)
    viagem = c1.selectbox("Viagem", ["(todas)", *sorted(df["rota_id"].unique())],
                          format_func=lambda i: nomes.get(i, i))
    fonte = c2.selectbox("Fonte", ["(todas)", *sorted(df["fonte"].unique())],
                         format_func=lambda f: NOMES_FONTES.get(f, f))
    d = df.copy()
    if viagem != "(todas)":
        d = d[d["rota_id"] == viagem]
    if fonte != "(todas)":
        d = d[d["fonte"] == fonte]
    if d.empty:
        st.info("Sem dados para esse filtro.")
        return

    # compara cada preço com o preço "típico" (mediana) da mesma busca na mesma fonte
    d["dif"] = (d["preco"] / d.groupby(["chave", "fonte"])["preco"].transform("median") - 1) * 100
    d["dia_n"] = d["coleta"].dt.weekday
    d["dia"] = d["dia_n"].map(lambda i: DIAS[i])
    d["hora"] = d["coleta"].dt.hour.map(lambda h: f"{h:02d}h")
    dias_de_dados = (d["coleta"].max() - d["coleta"].min()).days + 1
    if dias_de_dados < 21:
        st.warning(f"Por enquanto há **{dias_de_dados} dia(s)** de coletas. A análise fica confiável com "
                   "3 a 4 semanas; antes disso, as diferenças podem ser acaso.")

    grade = d.groupby(["dia_n", "dia", "hora"], as_index=False).agg(dif=("dif", "mean"), n=("dif", "size"))
    lim = max(5.0, float(grade["dif"].abs().max()))
    base = alt.Chart(grade).encode(
        x=alt.X("hora:O", title="Horário da coleta (Recife)"),
        y=alt.Y("dia:O", title=None, sort=DIAS),
    )
    mapa = base.mark_rect().encode(
        color=alt.Color("dif:Q", title="% vs. normal",
                        scale=alt.Scale(scheme="redyellowgreen", reverse=True, domain=[-lim, lim])),
        tooltip=[alt.Tooltip("dia:O", title="Dia"), alt.Tooltip("hora:O", title="Hora"),
                 alt.Tooltip("dif:Q", title="% vs. normal", format="+.1f"),
                 alt.Tooltip("n:Q", title="Nº de preços")])
    texto = base.mark_text(fontSize=11).encode(text=alt.Text("dif:Q", format="+.0f"))
    st.altair_chart(mapa + texto, use_container_width=True)
    st.caption("Verde = preços abaixo do normal daquela busca; vermelho = acima. O número é a diferença média "
               "em %. O monitor coleta a cada 2h, então só aparecem os horários das rodadas.")

    por_dia = d.groupby("dia_n")["dif"].mean()
    por_hora = d.groupby(d["coleta"].dt.hour)["dif"].mean()
    c1, c2 = st.columns(2)
    c1.metric("Melhor dia (até agora)", DIAS[int(por_dia.idxmin())], f"{por_dia.min():+.1f}% vs. normal",
              delta_color="inverse")
    c2.metric("Melhor horário (até agora)", f"{int(por_hora.idxmin()):02d}h", f"{por_hora.min():+.1f}% vs. normal",
              delta_color="inverse")


def tela_buscas() -> None:
    cabecalho("🔎 Histórico de buscas", "Todas as leituras de preço guardadas, com filtros e download da planilha.",
              "- Filtre por viagem, fonte e período.\n- Use o download para abrir no Excel/Numbers.")
    df = historico()
    if df.empty:
        sem_dados()
        return
    nomes = nomes_por_id()
    c1, c2, c3 = st.columns(3)
    sel_v = c1.multiselect("Viagens", sorted(df["rota_id"].unique()), format_func=lambda i: nomes.get(i, i),
                           placeholder="Todas")
    sel_f = c2.multiselect("Fontes", sorted(df["fonte"].unique()), format_func=lambda f: NOMES_FONTES.get(f, f),
                           placeholder="Todas")
    ini, fim = df["coleta"].min().date(), df["coleta"].max().date()
    periodo = c3.date_input("Coletas entre", value=(ini, fim), format="DD/MM/YYYY")
    d = df
    if sel_v:
        d = d[d["rota_id"].isin(sel_v)]
    if sel_f:
        d = d[d["fonte"].isin(sel_f)]
    if isinstance(periodo, tuple) and len(periodo) == 2:
        d = d[(d["coleta"].dt.date >= periodo[0]) & (d["coleta"].dt.date <= periodo[1])]
    d = d.sort_values("coleta", ascending=False)

    tabela = pd.DataFrame({
        "Coleta": d["coleta"],
        "Viagem": d["rota_id"].map(lambda i: nomes.get(i, i)),
        "Trecho": d["origem"] + " → " + d["destino"],
        "Ida": d["ida"].map(fmt_data), "Volta": d["volta"].map(fmt_data),
        "Fonte": d["fonte"].map(lambda f: NOMES_FONTES.get(f, f)),
        "Preço": d["preco"].map(brl),
        "Cia": d["companhia"],
        "Saída (ida)": d["ida_partida"].map(fmt_quando), "Chegada (ida)": d["ida_chegada"].map(fmt_quando),
        "Escalas (ida)": d["ida_conexoes"].map(fmt_conexoes),
        "Saída (volta)": d["volta_partida"].map(fmt_quando), "Chegada (volta)": d["volta_chegada"].map(fmt_quando),
        "Escalas (volta)": d["volta_conexoes"].map(fmt_conexoes),
        "Onde comprar": d["vendedor"], "Avisos": d["avisos"], "Nível (Google)": d["nivel_preco"],
        "Link": d["link"],
    })
    st.caption(f"{len(tabela)} preço(s) encontrados.")
    st.dataframe(tabela, hide_index=True, use_container_width=True, column_config={
        "Coleta": st.column_config.DatetimeColumn(format="DD/MM/YYYY HH:mm"),
        "Link": st.column_config.LinkColumn(display_text="abrir"),
    })
    planilha = tabela.assign(Coleta=tabela["Coleta"].dt.strftime("%d/%m/%Y %H:%M"), **{"Preço": d["preco"]})
    st.download_button("⬇️ Baixar planilha (abre no Excel/Numbers)",
                       planilha.to_csv(index=False, sep=";", decimal=",").encode("utf-8-sig"),
                       file_name=f"historico_passagens_{date.today():%Y-%m-%d}.csv", mime="text/csv")


def alternar_fonte(fonte: str, chave: str) -> None:
    desligadas = set(ler_pausas(PASTA_CONFIG))
    if st.session_state[chave]:
        desligadas.discard(fonte)
    else:
        desligadas.add(fonte)
    salvar_pausas(PASTA_CONFIG, sorted(desligadas))
    st.toast(f"{NOMES_FONTES.get(fonte, fonte)} {'ligada' if st.session_state[chave] else 'desligada'}", icon="✅")


def tela_parar() -> None:
    cabecalho("⏸️ Pausar e parar", "Ligar e desligar viagens e fontes, e interromper uma busca em andamento no GitHub.",
              "- As mudanças valem a partir da próxima rodada do monitor, depois de publicar.\n"
              "- **Parar agora** cancela a execução que está rodando no GitHub.")
    lista = viagens()

    st.subheader("Viagens")
    if not lista:
        st.caption("Nenhuma viagem cadastrada.")
    for v in lista:
        chave = f"tg_parar_{v['id']}"
        st.toggle(nome_viagem(v), value=bool(v.get("ativa", True)), key=chave,
                  on_change=alternar_viagem, args=(v["id"], chave))

    st.subheader("Fontes")
    st.caption("Desligar uma fonte vale para todas as viagens.")
    desligadas = set(ler_pausas(PASTA_CONFIG))
    usadas = {f for v in lista for f in v.get("fontes") or []}
    for f in [*FONTES_OK, *[x for x in FONTES_BLOQUEADAS if x in usadas | desligadas]]:
        chave = f"tg_fonte_{f}"
        st.toggle(NOMES_FONTES.get(f, f), value=f not in desligadas, key=chave,
                  on_change=alternar_fonte, args=(f, chave))

    st.subheader("Descanso automático")
    estado = DADOS / "estado.json"
    agora = datetime.now(timezone.utc)
    pausas = {}
    if estado.exists():
        pausas = {f: datetime.fromisoformat(a) for f, a in
                  (json.loads(estado.read_text(encoding="utf-8")).get("pausa") or {}).items()}
    ativas = {f: a for f, a in pausas.items() if a > agora}
    if ativas:
        for f, a in ativas.items():
            local = pd.Timestamp(a).tz_convert(FUSO)
            st.warning(f"**{NOMES_FONTES.get(f, f)}** bloqueou 2 vezes seguidas e está descansando até "
                       f"{local:%d/%m %H:%M}.")
    else:
        st.caption("Nenhuma fonte descansando. (Quando um site bloqueia 2 vezes seguidas, ele descansa "
                   f"{geral().pausa_apos_bloqueio_horas:g}h sozinho.)")

    st.subheader("Parar uma execução que está rodando agora")
    rodando = [r for r in execucoes(5) if r["status"] in ("in_progress", "queued")]
    if not rodando:
        st.caption("Nenhuma execução rodando no GitHub agora.")
    for r in rodando:
        quando = pd.Timestamp(r["createdAt"]).tz_convert(FUSO)
        if st.button(f"⏹️ Parar agora a execução das {quando:%H:%M}", key=f"parar_{r['databaseId']}"):
            ok, saida = _cmd("gh", "run", "cancel", str(r["databaseId"]), "--repo", REPO, timeout=30)
            (st.success if ok else st.error)("Pedido de parada enviado." if ok else saida)

    ultima = DADOS / "ultima_execucao.json"
    if ultima.exists():
        info = json.loads(ultima.read_text(encoding="utf-8"))
        quando = pd.Timestamp(info["data_hora_utc"]).tz_convert(FUSO)
        st.caption(f"Última rodada registrada: {quando:%d/%m/%Y %H:%M} · {info.get('precos_registrados', 0)} "
                   f"preço(s) · {info.get('alertas', 0)} aviso(s).")


@st.cache_data(ttl=300, show_spinner=False)
def saldo_google() -> dict | None:
    try:
        from dotenv import load_dotenv

        from monitor.fontes.google_flights import saldo_serpapi
        load_dotenv(RAIZ / ".env")
        chave = os.getenv("SERPAPI_KEY")
        return saldo_serpapi(chave) if chave else None
    except Exception:  # noqa: BLE001
        return None


def tela_testar() -> None:
    cabecalho("🧪 Testar uma viagem", "Faz uma busca de verdade agora e mostra o resultado (não avisa e não grava no histórico).",
              "- Escolha a viagem e as fontes; o Google Flights gasta cota (o saldo aparece antes).\n"
              "- O resultado aparece embaixo, ao terminar.")
    lista = viagens()
    if not lista:
        st.info("Cadastre uma viagem primeiro.")
        return
    ids = [v["id"] for v in lista]
    if st.session_state.get("testar_sel") not in ids:
        st.session_state["testar_sel"] = ids[0]
    nomes_t = nomes_unicos(lista)
    sel = st.selectbox("Viagem", ids, key="testar_sel", format_func=lambda i: nomes_t.get(i, i))
    v = next(x for x in lista if x["id"] == sel)
    fontes = st.multiselect("Fontes", v.get("fontes") or [], default=v.get("fontes") or [], key=f"testar_fontes_{sel}",
                            format_func=lambda f: NOMES_FONTES.get(f, f))
    try:
        n = len(consultas(v))
    except Exception as e:  # noqa: BLE001
        st.error(str(e))
        return
    if n == 0:
        st.warning("Todas as datas desta viagem já passaram.")
        return
    st.markdown(f"**{n} busca(s) por fonte.**")
    if "google_flights" in fontes:
        s = saldo_google()
        saldo = (f"Saldo agora: **{s['cota'] - s['usados']} de {s['cota']}**, renova em {fmt_data(s['renovacao'])}."
                 if s else "Não consegui consultar o saldo agora.")
        st.warning(f"Cada data no Google Flights gasta 1 busca da cota mensal (no máximo 5 neste teste). {saldo}")
    st.caption("Tempo: o Skiplagged leva de 10 a 40 segundos por busca; a Kayak, cerca de 25 segundos.")

    if not st.button("▶️ Rodar o teste agora", type="primary", disabled=not fontes):
        return
    cmd = [sys.executable, "-m", "monitor", "--simular", "--config", str(CONFIG), "--dados", str(DADOS),
           "--rota", sel, "--fontes", *fontes]
    env = {**os.environ, "PYTHONPATH": str(RAIZ / "src")}
    resultados, saida = [], []
    with st.status("Buscando… pode levar alguns minutos.", expanded=True) as status:
        proc = subprocess.Popen(cmd, cwd=RAIZ, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True)
        for linha in proc.stdout:
            saida.append(linha.rstrip())
            m = re.search(r"(INFO|WARNING|ERROR)\s+(\w+)\s+(.+) → (.+)$", linha)
            if m and m[2] in NOMES_FONTES:
                resultados.append(m[0])
                st.write(f"{NOMES_FONTES[m[2]]}: {m[3].strip()} → **{m[4].strip()}**")
            elif re.search(r"WARNING|ERROR", linha):
                st.write("⚠️ " + re.sub(r"^\S+\s+(WARNING|ERROR)\s+", "", linha.strip()))
        proc.wait()
        status.update(label="Teste concluído." if proc.returncode == 0 else "Teste terminou com falhas.",
                      state="complete" if proc.returncode == 0 else "error", expanded=True)
    if not resultados:
        st.warning("Nenhum resultado de busca apareceu. Abra o registro completo abaixo.")
    alertas = "\n".join(saida).split("--- ALERTA (simulação, não enviado) ---")[1:]
    for a in alertas:
        with st.expander("🔔 Aviso que seria enviado no Telegram"):
            st.text(a.strip().split("\n\n")[0])
    with st.expander("Registro completo (para o Claude analisar, se der problema)"):
        st.code("\n".join(saida) or "(vazio)")


REPO = "mycaeldemouradias/monitor-de-passagens"


def limpar_auxiliares() -> int:
    """Apaga os arquivos "._*" que o macOS cria no SSD (exFAT). Não são dados; só atrapalham."""
    n = 0
    for p in RAIZ.rglob("._*"):
        if ".venv" not in p.parts and p.is_file():
            p.unlink(missing_ok=True)
            n += 1
    return n


DONO = REPO.split("/")[0]  # a conta do GitHub dona do monitor


def _token_do_dono() -> str | None:
    """Token da conta dona, mesmo que outra conta esteja ativa no `gh` (o Mac também tem a RayPesquisa,
    que não pode mexer neste repositório: em 23/11/2026 o "Buscar agora" deu HTTP 403 por isso)."""
    try:
        r = subprocess.run(["gh", "auth", "token", "--user", DONO], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def _cmd(*args: str, timeout: int = 120) -> tuple[bool, str]:
    """Roda git/gh na pasta do projeto, sempre com a conta dona do monitor. Devolve (deu_certo, saída)."""
    args_l, env = list(args), None
    if args_l and args_l[0] in ("gh", "git"):
        token = _token_do_dono()
        if token and args_l[0] == "gh":
            env = {**os.environ, "GH_TOKEN": token}
        elif token:  # git: a senha vem da variável de ambiente (não fica no comando nem em arquivo)
            env = {**os.environ, "MONITOR_GH_TOKEN": token}
            args_l[1:1] = ["-c", "credential.helper=", "-c", "credential.helper=!f() { echo "
                           f'"username={DONO}"; echo "password=$MONITOR_GH_TOKEN"; }}; f']
    try:
        r = subprocess.run(args_l, cwd=RAIZ, capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    return r.returncode == 0, (r.stdout + r.stderr).strip()


def _pendentes() -> list[str]:
    try:
        from monitor.cofre import pendentes
        return pendentes(RAIZ)
    except Exception:  # noqa: BLE001
        return []


def _baixar() -> tuple[bool, str]:
    """git pull + abre o histórico criptografado (sem mexer na tela: roda também em segundo plano)."""
    from monitor.cofre import abrir
    from monitor.hospedagem import gravar_precos, juntar, ler_precos
    # merge (e não rebase): no SSD exFAT o macOS cria "._*" no meio do rebase e ele trava (visto em 21/11)
    limpar_auxiliares()
    ok, saida = _cmd("git", "pull", "--no-rebase", "--no-edit")
    if not ok:
        if (RAIZ / ".git" / "MERGE_HEAD").exists():  # conflito: desfaz, para não deixar o Git no meio do caminho
            _cmd("git", "merge", "--abort")
        return False, saida
    hosp_local = ler_precos(DADOS / "hospedagens.json")  # preços buscados aqui no Mac não se perdem
    abertos = abrir(RAIZ, "dados")
    gravar_precos(juntar(hosp_local, ler_precos(DADOS / "hospedagens.json")), DADOS / "hospedagens.json")
    limpar_auxiliares()
    return True, f"{len(abertos)} arquivo(s) de dados atualizados."


def baixar_novidades() -> tuple[bool, str]:
    """Traz os commits do GitHub (preços novos) e abre o histórico criptografado."""
    with sincronia().trava:
        ok, msg = _baixar()
    st.cache_data.clear()
    return ok, msg


SINCRONIA_S = 120  # de quanto em quanto tempo o painel confere se o GitHub tem preços novos
RESERVA_H = 2.25   # o GitHub ficou mais que isso sem começar uma busca: o Mac dispara uma (reserva do relógio)
RESERVA_CONFERE_S = 600


class _Sincronia:
    """Confere o GitHub em segundo plano e baixa sozinho os preços novos (de rodadas automáticas ou manuais).
    As telas abertas percebem pela `versao` e se atualizam."""

    def __init__(self, pedido: dict) -> None:
        import threading
        self.trava = threading.RLock()   # um comando Git por vez (botões e segundo plano)
        self.pedido = pedido             # o mesmo do botão "Buscar agora" (evita pedir 2 buscas)
        self.disparou: datetime | None = None
        self._vigiado = 0.0
        self.versao = 0
        self.baixado: datetime | None = None
        self.erro = ""
        threading.Thread(target=self._rodar, daemon=True, name="sincronia-github").start()

    def _rodar(self) -> None:
        import time
        while True:
            try:
                self.conferir()
                if time.time() - self._vigiado >= RESERVA_CONFERE_S:
                    self._vigiado = time.time()
                    self.vigiar()
            except Exception as e:  # noqa: BLE001 — nunca derruba o painel
                self.erro = str(e)[:300]
            time.sleep(SINCRONIA_S)

    def vigiar(self) -> None:
        """Reserva do relógio do GitHub: com o painel aberto, se nenhuma busca começou nas últimas 2h15
        (e nenhuma está rodando ou na fila), o Mac pede uma."""
        if not (RAIZ / ".git").exists() or os.getenv("MONITOR_DADOS"):
            return
        runs = execucoes(5)
        if not runs or any(r["status"] != "completed" for r in runs):
            return
        ultima = max(datetime.fromisoformat(r["createdAt"].replace("Z", "+00:00")) for r in runs)
        if datetime.now(timezone.utc) - ultima < timedelta(hours=RESERVA_H):
            return
        with self.pedido["trava"]:
            if time.time() - self.pedido["quando"] < 120:
                return
            self.pedido["quando"] = time.time()
            ok, saida = _cmd("gh", "workflow", "run", "monitor.yml", "--repo", REPO, timeout=30)
            if ok:
                self.disparou = datetime.now()
            else:
                self.pedido["quando"] = 0.0
                self.erro = saida[:300]

    def conferir(self) -> None:
        if not (RAIZ / ".git").exists() or os.getenv("MONITOR_DADOS"):  # painel de teste (cópias): não mexe no Git
            return
        with self.trava:
            ok, saida = _cmd("git", "fetch", "-q", timeout=60)
            if not ok:
                self.erro = saida[:300]
                return
            ok, n = _cmd("git", "rev-list", "--count", "HEAD..origin/main")
            if not (ok and n.strip().isdigit() and int(n) > 0):
                return
            ok, saida = _baixar()
        if ok:
            self.baixado, self.erro = datetime.now(), ""
            self.versao += 1
        else:
            self.erro = saida[:300]


@st.cache_resource
def sincronia() -> _Sincronia:
    return _Sincronia(ultimo_pedido())


@st.cache_resource
def ultimo_pedido() -> dict:
    """Hora do último "Buscar agora" (vale para todas as abas abertas do painel)."""
    import threading
    return {"quando": 0.0, "trava": threading.Lock()}


@st.fragment(run_every=30)
def aviso_sincronia() -> None:
    """Na barra lateral: quando chegam preços novos do GitHub, recarrega a tela sozinha."""
    s = sincronia()
    vista = st.session_state.setdefault("sinc_versao", s.versao)
    if s.versao != vista:
        st.session_state["sinc_versao"] = s.versao
        st.cache_data.clear()
        st.rerun(scope="app")
    if s.erro:
        st.caption("⚠️ Não consegui baixar os preços novos do GitHub sozinho. Mostre ao Claude: " + s.erro[:150])
    elif s.baixado:
        st.caption(f"🔄 Preços do GitHub baixados sozinhos às {s.baixado:%H:%M} (confere a cada {SINCRONIA_S // 60} min).")
    else:
        st.caption(f"🔄 Confere o GitHub a cada {SINCRONIA_S // 60} min e baixa os preços novos sozinho.")
    if s.disparou:
        st.caption(f"⏰ O GitHub passou de 2h sem buscar: o Mac pediu uma busca às {s.disparou:%H:%M}.")


def publicar() -> tuple[bool, str]:
    with sincronia().trava:
        return _publicar()


def _publicar() -> tuple[bool, str]:
    from monitor.cofre import fechar
    mudaram = fechar(RAIZ, "config")
    if mudaram:
        ok, saida = _cmd("git", "add", *mudaram)
        if not ok:
            return False, saida
        ok, saida = _cmd("git", "commit", "-m", "viagens: atualizadas pelo painel")
        if not ok:
            return False, saida
    ok, saida = baixar_novidades()
    if not ok:
        return False, saida
    ok, saida = _cmd("git", "push")
    if not ok:
        return False, saida
    return True, "Publicado." if mudaram else "Não havia mudanças nas viagens; os preços novos foram baixados."


def execucoes(limite: int = 8) -> list[dict]:
    ok, saida = _cmd("gh", "run", "list", "--repo", REPO, "--workflow", "monitor.yml", "--limit", str(limite), "--json",
                     "databaseId,status,conclusion,createdAt,event,url,displayTitle", timeout=30)
    return json.loads(saida) if ok and saida.startswith("[") else []


def _env() -> dict:
    from dotenv import dotenv_values
    return dotenv_values(RAIZ / ".env")


def _gravar_env(nome: str, valor: str) -> None:
    arq = RAIZ / ".env"
    linhas = arq.read_text(encoding="utf-8").splitlines()
    novas = [f"{nome}={valor}" if l.strip().startswith(f"{nome}=") else l for l in linhas]
    if not any(l.strip().startswith(f"{nome}=") for l in linhas):
        novas.append(f"{nome}={valor}")
    arq.write_text("\n".join(novas) + "\n", encoding="utf-8")


def tela_avisos() -> None:
    from monitor.notificacao import conversas_do_bot
    cabecalho("📣 Onde chegam os avisos", "Os avisos e o resumo diário vão para todas as conversas marcadas aqui.",
              "- **Para incluir um grupo:** adicione o bot ao grupo no Telegram, mande qualquer mensagem lá e clique em "
              "**Procurar conversas do bot** (o Telegram só mostra as últimas ~24h).\n"
              "- Marque as conversas e salve; o teste manda uma mensagem para conferir.")
    env = _env()
    token, atuais = env.get("TELEGRAM_BOT_TOKEN"), [c.strip() for c in (env.get("TELEGRAM_CHAT_ID") or "").split(",") if c.strip()]
    if not token:
        st.error("Falta o TELEGRAM_BOT_TOKEN no .env.")
        return
    if st.button("🔎 Procurar conversas do bot"):  # só com clique: abrir a página não consulta o Telegram
        try:
            st.session_state["conversas"] = conversas_do_bot(token)
        except Exception as e:  # noqa: BLE001
            st.error(f"Não consegui falar com o Telegram ({type(e).__name__}).")
            st.session_state["conversas"] = {}
    achadas = dict(st.session_state.get("conversas") or {})
    for c in atuais:  # as que já recebem avisos aparecem mesmo que o Telegram não as mostre agora
        achadas.setdefault(c, {"tipo": "?", "nome": "(conversa já cadastrada)", "saiu": False})
    tipos = {"private": "👤 privado", "group": "👥 grupo", "supergroup": "👥 grupo", "channel": "📢 canal"}
    escolhidas = []
    for cid, info in achadas.items():
        rotulo_c = f"{tipos.get(info['tipo'], '💬')} · {info['nome']}" + (" — o bot saiu deste grupo" if info["saiu"] else "")
        if st.checkbox(rotulo_c, value=cid in atuais and not info["saiu"], key=f"chat_{cid}", disabled=info["saiu"]):
            escolhidas.append(cid)
    if sorted(escolhidas) != sorted(atuais):
        st.warning("Você mudou as conversas. Clique em salvar para valer.")
        if st.button("💾 Salvar e enviar ao GitHub", type="primary", disabled=not escolhidas):
            valor = ",".join(escolhidas)
            _gravar_env("TELEGRAM_CHAT_ID", valor)
            ok, saida = True, ""
            if (RAIZ / ".git").exists():
                try:
                    r = subprocess.run(["gh", "secret", "set", "TELEGRAM_CHAT_ID", "--repo", REPO], input=valor,
                                       text=True, capture_output=True, cwd=RAIZ, timeout=60)
                    ok, saida = r.returncode == 0, r.stderr[:300]
                except (OSError, subprocess.TimeoutExpired) as e:
                    ok, saida = False, str(e)
            (st.success if ok else st.error)("Salvo no Mac e no GitHub." if ok else f"Salvo no Mac, mas não no GitHub: {saida}")
    if st.button("✉️ Mandar mensagem de teste para as conversas salvas"):
        from monitor import notificacao
        os.environ.update({"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": _env().get("TELEGRAM_CHAT_ID") or ""})
        res = notificacao.enviar("✅ Teste do Monitor de Passagens: este lugar vai receber os avisos.")
        (st.success if res.get("telegram") == "ok" else st.error)(
            "Mensagem enviada." if res.get("telegram") == "ok" else "Falhou. Peça ajuda ao Claude.")


def tela_publicar() -> None:
    cabecalho("☁️ Salvar e publicar", "Tudo o que você muda fica salvo no Mac na hora; publicar envia ao GitHub.",
              "- **☁️ Publicar** criptografa as viagens e envia ao GitHub (o monitor só vê depois disso).\n"
              "- **⬇️ Baixar** traz os preços novos (o painel também faz isso sozinho).\n"
              "- **Buscar agora** pede uma busca no GitHub fora do horário.")
    if not (RAIZ / ".git").exists():
        st.info("O projeto ainda não está ligado ao GitHub.")
        return
    pend = _pendentes()
    # envios guardados no Mac que não chegaram ao GitHub (ex.: o envio falhou)
    ok, n = _cmd("git", "rev-list", "--count", "--no-merges", "origin/main..HEAD")
    presos = int(n) if ok and n.strip().isdigit() else 0
    if pend:
        st.warning("Você tem mudanças **ainda não enviadas** ao GitHub (viagens ou pausas). "
                   "O monitor no GitHub só vê as mudanças depois de publicar.")
    elif presos:
        st.warning(f"{presos} envio(s) ficaram **só no Mac** (o envio ao GitHub falhou). Clique em Publicar.")
    else:
        st.caption("Nenhuma mudança de viagens esperando para ser enviada.")
    c1, c2 = st.columns(2)
    if c1.button("☁️ Publicar no GitHub", type="primary", disabled=not (pend or presos),
                 help="Criptografa suas viagens, envia ao GitHub e já baixa os preços novos."):
        with st.spinner("Publicando…"):
            limpar_auxiliares()
            ok, msg = publicar()
        (st.success if ok else st.error)(msg if ok else "Não consegui publicar. Mostre isto ao Claude:\n\n" + msg)
    if c2.button("⬇️ Baixar preços novos do GitHub",
                 help="Traz o histórico mais recente (criptografado) e abre aqui no Mac para os gráficos."):
        with st.spinner("Baixando…"):
            ok, msg = baixar_novidades()
        (st.success if ok else st.error)(msg if ok else "Não consegui baixar. Mostre isto ao Claude:\n\n" + msg)

    st.subheader("Buscar agora no GitHub")
    st.caption("Não precisa esperar a próxima rodada automática (a cada 2h). Os preços entram no histórico e, "
               "se baterem as regras, chega aviso no Telegram. Quando a busca terminar (~30 a 45 min), o painel baixa os preços novos sozinho.")
    so_sk = st.toggle("Só Skiplagged (não gasta a cota do Google)", value=True)
    rodando = [r for r in execucoes(5) if r["status"] in ("in_progress", "queued", "waiting", "pending")]
    # o GitHub leva alguns segundos para mostrar a busca pedida: sem isto, um 2º clique pedia outra igual
    pedido = ultimo_pedido()
    recente = time.time() - pedido["quando"] < 120
    if rodando or recente:
        st.info("Já tem uma busca rodando no GitHub. Espere ela terminar (acompanhe em Últimas execuções) "
                "antes de pedir outra.")
    if st.button("▶️ Buscar agora", disabled=bool(rodando or recente)):
        with pedido["trava"]:
            if time.time() - pedido["quando"] >= 120:
                pedido["quando"] = time.time()
                args = ["gh", "workflow", "run", "monitor.yml", "--repo", REPO]
                if so_sk:
                    args += ["-f", "fontes=skiplagged"]
                ok, saida = _cmd(*args, timeout=30)
                if not ok:
                    pedido["quando"] = 0.0
                (st.success if ok else st.error)("Pedido enviado. Acompanhe abaixo em Últimas execuções."
                                                 if ok else saida)

    st.subheader("Últimas execuções no GitHub")
    runs = execucoes()
    if not runs:
        st.caption("Não consegui consultar o GitHub agora (ou ainda não houve execuções).")
        return
    nomes = {"completed": "terminou", "in_progress": "rodando", "queued": "na fila"}
    resultados = {"success": "✅ ok", "failure": "❌ falhou", "cancelled": "⏹️ parada", "": ""}
    tabela = pd.DataFrame([{
        "Quando": pd.Timestamp(r["createdAt"]).tz_convert(FUSO).tz_localize(None),
        "Tipo": "automática" if r["event"] == "schedule" else "manual",
        "Situação": nomes.get(r["status"], r["status"]),
        "Resultado": resultados.get(r.get("conclusion") or "", r.get("conclusion")),
        "Detalhes": r["url"],
    } for r in runs])
    st.dataframe(tabela, hide_index=True, use_container_width=True, column_config={
        "Quando": st.column_config.DatetimeColumn(format="DD/MM HH:mm"),
        "Detalhes": st.column_config.LinkColumn(display_text="abrir no GitHub")})


# ----------------------------------------------------------------- navegação
st.set_page_config(page_title="Monitor de Passagens", page_icon="✈️", layout="wide")
def tela_hospedagens() -> None:
    from monitor.hospedagem import ConfigHosp, Grupo, gravar_config, ler_precos, link_limpo, quarto
    from monitor.viagens import criar_id
    cabecalho("🏠 Hospedagens", "Onde você dorme em cada cidade e os links de Airbnb/Booking que o monitor consulta.",
              "- O painel sugere a hospedagem de cada noite pela **cidade onde você chegou**.\n"
              "- Busca no Airbnb e no Booking o preço dos seus links **para as datas exatas de cada roteiro** e soma com os voos.\n"
              "- No calendário (🏨 Estadias, em Meu roteiro) você troca onde dorme.\n"
              "- Cidades sem cadastro ficam **sem hospedagem** (ex.: volta para o aeroporto).")
    cfg, _ = hospedagem_atual()
    cfg = cfg or ConfigHosp()
    todos_a = aeroportos()
    if "hosp_grupos" not in st.session_state:
        st.session_state["hosp_grupos"] = [{"id": g.id, "nome": g.nome, "aeroportos": list(g.aeroportos),
                                            "links": "\n".join(g.links)} for g in cfg.grupos]
    grupos = st.session_state["hosp_grupos"]

    with st.container(border=True):
        c1, c2 = st.columns([1, 3])
        hospedes = c1.number_input("Hóspedes", 1, 16, _limitar(cfg.hospedes, 1, 16))
        casa = c2.multiselect("👪 Casa de família/amigos (não paga)", list(todos_a), default=[a for a in cfg.casa if a in todos_a],
                              format_func=rotulo, help="Chegando por estes aeroportos, as noites ficam como casa (R$ 0).")
    for i, g in enumerate(grupos):
        with st.container(border=True):
            c1, c2 = st.columns([3, 1], vertical_alignment="bottom")
            g["nome"] = c1.text_input("Lugar", g["nome"], key=f"hosp_nome_{i}", placeholder="Ex.: Lisboa/Almada")
            if c2.button("🗑️ Remover", key=f"hosp_del_{i}", use_container_width=True):
                grupos.pop(i)
                st.rerun()
            g["aeroportos"] = st.multiselect(
                "Sugerir este lugar quando eu chegar por", list(todos_a), default=[a for a in g["aeroportos"] if a in todos_a],
                format_func=rotulo, key=f"hosp_aer_{i}",
                help="Ex.: chegando pelo Porto (OPO) você dorme em Lisboa: ponha OPO aqui. Pode ficar vazio: aí o lugar "
                     "só entra quando você escolher na noite.")
            g["links"] = st.text_area("Links do Airbnb ou do Booking (um por linha)", g["links"], key=f"hosp_links_{i}", height=110)
            ruins = [l for l in g["links"].splitlines() if l.strip() and not quarto(l)]
            if ruins:
                st.warning("Estes não são links de anúncio do Airbnb (…airbnb.com.br/rooms/…) nem de hotel do Booking "
                           "(…booking.com/hotel/…) e serão ignorados: "
                           + ", ".join(ruins[:3]))
    c1, c2, _ = st.columns([1, 1, 2])
    if c1.button("➕ Novo lugar"):
        grupos.append({"id": "", "nome": "", "aeroportos": [], "links": ""})
        st.rerun()
    # lugar sem nome: antes sumia ao salvar, levando aeroportos e links junto
    sem_nome = [i + 1 for i, g in enumerate(grupos) if not g["nome"].strip() and (g["aeroportos"] or g["links"].strip())]
    if sem_nome:
        st.warning("Dê um nome ao(s) lugar(es) " + ", ".join(f"nº {n}" for n in sem_nome)
                   + " antes de salvar (eles têm aeroportos ou links).")
    if c2.button("💾 Salvar", type="primary", disabled=bool(sem_nome),
                 help="Todos os lugares com aeroportos ou links precisam de nome." if sem_nome else None):
        novos, ids = [], set()
        for g in grupos:
            if not g["nome"].strip():  # só sobram linhas totalmente em branco
                continue
            gid = g["id"] or criar_id(g["nome"], ids)
            ids.add(gid)
            links = list(dict.fromkeys(link_limpo(q) for l in g["links"].splitlines() if (q := quarto(l))))
            novos.append(Grupo(gid, g["nome"].strip(), list(g["aeroportos"]), links))
        try:
            gravar_config(ConfigHosp(int(hospedes), list(casa), novos, cfg.acompanhar), PASTA_CONFIG / "hospedagens.yaml")
        except OSError as e:
            st.error(f"Não consegui salvar: {e}")
        else:
            del st.session_state["hosp_grupos"]
            st.toast("Hospedagens salvas no Mac. Para valer no GitHub e na página com senha: ☁️ Salvar e publicar.",
                     icon="💾")
            st.rerun()
    dados = ler_precos(DADOS / "hospedagens.json")
    if dados["precos"]:
        ok = sum(1 for p in dados["precos"].values() if p.get("total") is not None)
        st.caption(f"Preços guardados: {ok} com preço, {len(dados['precos']) - ok} sem vaga/fora das regras do anúncio"
                   + (f" · última busca automática: {fmt_quando(datetime.fromisoformat(dados['ultima_busca']).astimezone(ZoneInfo(FUSO)).isoformat())}"
                      if dados["ultima_busca"] else "")
                   + ". O GitHub busca de novo a cada 12h; no calendário há um botão 🔎 para buscar na hora.")



PAGINAS = {
    "viagens": st.Page(tela_viagens, title="Minhas viagens", icon="✈️", default=True),
    "calendario": st.Page(tela_calendario, title="Calendário e roteiros", icon="📅", url_path="calendario"),
    "simulador": st.Page(tela_simulador, title="Simular viagem", icon="🧮", url_path="simular"),
    "hospedagens": st.Page(tela_hospedagens, title="Hospedagens", icon="🏠", url_path="hospedagens"),
    "historico": st.Page(tela_historico, title="Preços ao longo do tempo", icon="📈", url_path="historico"),
    "analise": st.Page(tela_analise, title="Melhor dia e horário", icon="🗓️", url_path="analise"),
    "buscas": st.Page(tela_buscas, title="Histórico de buscas", icon="🔎", url_path="buscas"),
    "parar": st.Page(tela_parar, title="Pausar e parar", icon="⏸️", url_path="parar"),
    "avisos": st.Page(tela_avisos, title="Onde chegam os avisos", icon="📣", url_path="avisos"),
    "testar": st.Page(tela_testar, title="Testar uma viagem", icon="🧪", url_path="testar"),
    "publicar": st.Page(tela_publicar, title="Salvar e publicar", icon="☁️", url_path="publicar"),
}
def fechar_painel() -> None:
    """Encerra o painel (o servidor roda em segundo plano, sem janela do Terminal)."""
    import signal
    import threading
    threading.Timer(1.5, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()


# ----------------------------------------------------------------- peças comuns a todas as abas
def cabecalho(titulo: str, descricao: str, ajuda: str | None = None) -> None:
    """Cabeçalho padrão: título, uma linha de descrição e "❓ Como usar"."""
    c1, c2 = st.columns([6, 1], vertical_alignment="bottom")
    c1.title(titulo)
    if ajuda:
        with c2.popover("❓ Como usar", use_container_width=True):
            st.markdown(ajuda)
    st.caption(descricao)


@st.cache_data(ttl=120, show_spinner=False)
def _execucoes_recentes() -> list[dict]:
    return execucoes(5)


@st.cache_data(ttl=900, show_spinner=False)
def _saldo_google_cache() -> dict | None:
    return saldo_google()


def _nao_publicadas() -> int:
    if not (RAIZ / ".git").exists() or os.getenv("MONITOR_DADOS"):
        return 0
    ok, n = _cmd("git", "rev-list", "--count", "--no-merges", "origin/main..HEAD")
    return len(_pendentes()) + (int(n) if ok and n.strip().isdigit() else 0)


def barra_status() -> None:
    """Na lateral, igual em todas as abas: última coleta, próxima rodada, saldo do Google, não publicadas."""
    agora = datetime.now(timezone.utc)
    linhas = []
    try:
        ult = datetime.fromisoformat(json.loads((DADOS / "ultima_execucao.json").read_text(encoding="utf-8"))["data_hora_utc"])
        linhas.append(f"🕐 Última coleta: **{ult.astimezone(ZoneInfo(FUSO)):%d/%m %H:%M}** ({ha_quanto(horas_desde(ult, agora))})")
    except (OSError, ValueError, KeyError):
        linhas.append("🕐 Última coleta: —")
    try:
        lista_v = [v for v in viagens() if v.get("ativa", True)]
        uso = adultos_em_uso(lista_v)
        quer_um = _sim_ler().get("pessoas", "grupo") == "1"
        pedido = lambda v: 1 if quer_um else _limitar(v.get("adultos") or 1, 1, 9)  # noqa: E731
        outras = sum(1 for v in lista_v if uso.get(v["id"]) != pedido(v))
        if outras:
            linhas.append(f"⏳ **{outras} viagem(ns)** ainda sem preço para {'1 pessoa' if quer_um else '2 pessoas'}: "
                          "mostram o outro até a busca certa chegar (as rodadas alternam 2 e 1 pessoa)")
    except Exception:  # noqa: BLE001 — o aviso nunca derruba a lateral
        pass
    if not os.getenv("MONITOR_DADOS"):
        runs = _execucoes_recentes()
        if any(r["status"] != "completed" for r in runs):
            linhas.append("🔄 Próxima rodada: **rodando agora**")
        elif runs:
            inicio = max(datetime.fromisoformat(r["createdAt"].replace("Z", "+00:00")) for r in runs)
            proxima = inicio + timedelta(hours=2)
            linhas.append(f"⏭️ Próxima rodada: **~{proxima.astimezone(ZoneInfo(FUSO)):%H:%M}**"
                          + (" (atrasada)" if proxima < agora else ""))
        s = _saldo_google_cache()
        if s:
            linhas.append(f"🔎 Google Flights: **{s['cota'] - s['usados']} de {s['cota']}** buscas no mês")
    st.caption("  \n".join(linhas))
    n = _nao_publicadas()
    if n:
        st.warning(f"{n} mudança(s) não publicada(s): o GitHub ainda não as vê.")
        if st.button("☁️ Publicar agora", key="status_publicar", use_container_width=True):
            with st.spinner("Publicando…"):
                limpar_auxiliares()
                ok, msg = publicar()
            (st.success if ok else st.error)(msg if ok else "Não consegui publicar. Mostre isto ao Claude:\n\n" + msg)


def ir_para_grafico(rota_id: str) -> None:
    """Abre "Preços ao longo do tempo" já nesta viagem."""
    st.session_state["hist_viagem"] = rota_id
    st.switch_page(PAGINAS["historico"])


def ir_para_calendario(ids: list[str]) -> None:
    """Abre o calendário mostrando só estas viagens (o filtro 🧭 Viagens volta a mostrar todas)."""
    st.session_state["cal_so"] = list(ids)
    st.switch_page(PAGINAS["calendario"])


with st.sidebar:
    st.caption("Monitor de Passagens · as mudanças ficam salvas no Mac na hora.")
    barra_status()
    aviso_sincronia()
    if st.button("⏻ Fechar painel", help="Desliga o painel. Para abrir de novo, use o atalho \"Abrir painel\"."):
        fechar_painel()
        st.success("Painel fechado. Pode fechar esta aba do navegador.")
        st.stop()
    if os.getenv("MONITOR_DADOS"):
        st.caption(f"Dados lidos de: {DADOS}")
escolher_tema()
st.navigation({
    "Planejar": [PAGINAS["viagens"], PAGINAS["calendario"], PAGINAS["simulador"], PAGINAS["hospedagens"]],
    "Acompanhar preços": [PAGINAS["historico"], PAGINAS["analise"], PAGINAS["buscas"]],
    "Configurar": [PAGINAS["parar"], PAGINAS["avisos"], PAGINAS["testar"], PAGINAS["publicar"]],
}).run()
