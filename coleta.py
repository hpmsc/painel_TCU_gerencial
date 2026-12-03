#!/usr/bin/env python3
"""
coleta.py — processos do TCU que têm o MPO (ou suas secretarias) como
unidade jurisdicionada.

DUAS FONTES, uma verificada e outra a configurar:

  1. BTCU (Boletim do TCU)  — VERIFICADA E FUNCIONANDO.
     PDFs públicos em sessoes-portal-ms.apps.tcu.gov.br. Cada edição declara
     "Unidade jurisdicionada:" por processo. Dá: número, relator, colegiado,
     assunto, natureza e movimentações (a seção do boletim indica a fase).
     NÃO dá o campo "Estado" (Aberto/Encerrado) — o boletim não publica isso.

  2. Pesquisa Integrada — A CONFIGURAR (veja PESQUISA_* abaixo).
     É a fonte que tem o filtro "Estado: Aberto". A API não é documentada;
     capture-a no navegador (F12 > Network) e preencha as constantes.
     Enquanto não estiver configurada, o painel indica isso explicitamente
     em vez de fingir que a lista está completa.

Uso:
    python coleta.py --saida site/dados.json
    python coleta.py --saida site/dados.json --desde-id 22110 --max-edicoes 1500
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import re
import sys
import tempfile
import unicodedata
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterator

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger("coleta")

# =========================================================================== #
# CONFIGURAÇÃO
# =========================================================================== #

BTCU_URL = "https://sessoes-portal-ms.apps.tcu.gov.br/api/sessoes/downloadPautaPublicada/{id}"

# Ids observados: 22110≈ago/2024, 22495≈abr/2025, 23186≈mar/2026, 23240≈mai/2026.
# Cerca de 1 id/dia, com lacunas (o id é compartilhado com outros documentos).
BTCU_ANCORA = 23240
BTCU_DATA_ANCORA = date(2026, 5, 15)
BTCU_MISSES = 45

# --- Pesquisa Integrada: endpoint público de processos (capturado no navegador)
# Traz o campo Estado (Aberto/Encerrado) e a lista completa, não só o que passou
# pelo boletim. É paginado: ?inicio= avança de QUANTIDADE em QUANTIDADE.
PESQUISA_BASE = "https://pesquisa.apps.tcu.gov.br/rest/publico/base/processo/documentosResumidos"
# 100 itens por página (o máximo que a API costuma aceitar) reduz o número de
# requisições pela metade em relação a 50. O teto de páginas evita paginação
# infinita: 40 x 100 = 4.000 processos por consulta, muito acima do que as
# buscas do MPO retornam na prática.
PESQUISA_QUANTIDADE = 100
PESQUISA_MAX_PAGINAS = 40
PESQUISA_ORDENACAO = "DTAUTUACAOORDENACAO desc, NUMEROCOMZEROS desc, KEY asc"

# O filtro por unidade exige correspondência com a grafia cadastrada, que varia
# (o órgão já se chamou "Ministério da Economia" e "Ministério do Planejamento,
# Desenvolvimento e Gestão"; secretarias trocam de vínculo). Buscar por termo
# livre, além do filtro estruturado, recupera o que a grafia exata perderia.
PESQUISA_UNIDADES = [
    'UNIDADESJURISDICIONADAS:("Ministério do Planejamento e Orçamento")',
    'UNIDADESJURISDICIONADAS:("Ministerio do Planejamento e Orcamento")',
    'UNIDADESJURISDICIONADAS:("Secretaria de Orçamento Federal")',
    'UNIDADESJURISDICIONADAS:("SOF/MPO - Secretaria de Orçamento Federal")',
    'UNIDADESJURISDICIONADAS:("Secretaria Nacional de Planejamento")',
    'UNIDADESJURISDICIONADAS:("Secretaria de Monitoramento e Avaliação")',
    'UNIDADESJURISDICIONADAS:("Secretaria de Coordenação e Governança das Empresas Estatais")',
    'UNIDADESJURISDICIONADAS:("Assessoria Especial de Controle Interno do Ministério do Planejamento e Orçamento")',
    'UNIDADESJURISDICIONADAS:("Secretaria-Executiva do Ministério do Planejamento e Orçamento")',
    'UNIDADESJURISDICIONADAS:("Ministério do Planejamento, Desenvolvimento e Gestão")',
    'UNIDADESJURISDICIONADAS:("Ministério da Economia")',
]

# Filtros por INTERESSADO: capturam processos em que o órgão do MPO não é a
# unidade jurisdicionada, mas consta como parte interessada — o caso típico da
# AECI e da Secretaria-Executiva. Complementa o filtro por unidade.
PESQUISA_INTERESSADOS = [
    'INTERESSADOS:("Assessoria Especial de Controle Interno do Ministério do Planejamento e Orçamento")',
    'INTERESSADOS:("Secretaria-Executiva do Ministério do Planejamento e Orçamento")',
    'INTERESSADOS:("Ministério do Planejamento e Orçamento")',
    'INTERESSADOS:("Ministerio do Planejamento e Orcamento")',
    'INTERESSADOS:("Secretaria de Orçamento Federal")',
    'INTERESSADOS:("Secretaria de Monitoramento e Avaliação de Políticas Públicas e Assuntos Econômicos")',
    'INTERESSADOS:("Secretaria Nacional de Planejamento")',
]

# Termos livres — a rede mais ampla. Buscam o nome do órgão em QUALQUER campo
# indexado, inclusive "Órgãos/Entidades fiscalizados", onde o MPO e suas
# secretarias aparecem como co-fiscalizados em processos cujo órgão PRINCIPAL é
# outro (tipicamente o Ministério da Fazenda). É o que captura fiscalizações
# conjuntas que os filtros estruturados de unidade não trazem.
#
# Para a SMA, busca-se o trecho ESTÁVEL do nome ("Monitoramento e Avaliação de
# Políticas Públicas"), não a frase completa: o nome longo varia (às vezes vem
# sem "e Assuntos Econômicos", às vezes com "Secretaria Nacional"), e a busca
# por frase exata perde essas variações — foi o que deixou o 017.191 escapar.
PESQUISA_TERMOS = [
    '"Ministério do Planejamento e Orçamento"',
    '"Ministerio do Planejamento e Orcamento"',
    '"Secretaria de Orçamento Federal"',
    '"Secretaria Nacional de Planejamento"',
    '"Monitoramento e Avaliação de Políticas Públicas"',
    '"Assessoria Especial de Controle Interno do Ministério do Planejamento e Orçamento"',
    '"Secretaria-Executiva do Ministério do Planejamento e Orçamento"',
]

# Endpoint de detalhe por número: traz MOVIMENTACOES e PECAS que a listagem
# resumida não inclui. Descoberto pelo padrão /doc/processo/{PROC sem zeros}.
PESQUISA_DETALHE = "https://pesquisa.apps.tcu.gov.br/rest/publico/base/processo/documento"

# Processos que devem entrar SEMPRE, buscados um a um pelo número — independem
# de o filtro de unidade os capturar. É a rede de segurança para os que somem.
#
# A lista fica num arquivo TEXTO separado ("Processos acompanhados.txt", na raiz;
# o nome antigo processos-acompanhados.txt também é aceito), que pode ser editado
# direto pelo GitHub sem tocar no código. A lista abaixo é só o fallback, usado
# se o arquivo não existir.
_GARANTIDOS_FALLBACK = [
    "022.756/2025-6", "005.405/2026-2", "022.852/2025-5", "017.106/2025-7",
    "025.632/2024-8", "005.104/2023-8", "007.158/2026-2", "011.685/2026-3",
    "011.526/2022-0", "008.723/2023-0",
    "011.358/2026-2", "024.312/2024-0", "024.381/2025-0",
    "017.191/2026-2", "017.183/2026-0", "024.216/2025-9",
]

# Órgãos manuais embutidos — segunda rede de segurança. Se o arquivo txt não for
# encontrado, estes ainda são aplicados, para que os processos de fiscalização
# conjunta (MPO/SMA como fiscalizados, que a API não expõe) apareçam classificados.
_ORGAOS_MANUAIS_FALLBACK = {
    "017.191/2026-2": ["MPO", "SMA"],
    "017.183/2026-0": ["MPO", "SOF"],
    "024.216/2025-9": ["MPO"],
}

RX_NUM_PROCESSO = re.compile(r"\d{3}\.\d{3}/\d{4}-\d")


NOMES_ACOMPANHADOS = ("Processos acompanhados.txt", "processos-acompanhados.txt")


def carregar_garantidos(caminho: str | None = None) -> tuple[list[str], dict[str, list[str]]]:
    """
    Lê a lista de processos acompanhados. Cada linha pode ser:
      - só o número:            017.191/2026-2
      - número + órgãos:        017.191/2026-2 = MPO, SMA

    A segunda forma serve para processos cujo vínculo com o MPO NÃO aparece na
    API de busca (ex.: órgão fiscalizado em fiscalização conjunta, que só consta
    na tela do processo). Assim você classifica manualmente o que a automação não
    alcança. Devolve (lista de números, mapa número→órgãos manuais).
    Ignora comentários (#) e linhas em branco; cai no fallback se o arquivo sumir.

    Procura o arquivo em vários lugares porque a coleta pode rodar de diretórios
    diferentes (raiz do repo, subpasta). Assim, não importa de onde `python
    coleta.py` é chamado — o arquivo é encontrado se existir no projeto.
    """
    import os
    aqui = os.path.dirname(os.path.abspath(__file__))
    nomes = (caminho,) if caminho else NOMES_ACOMPANHADOS
    candidatos_caminho = []
    for nome in nomes:
        candidatos_caminho += [
            nome,                                    # relativo ao diretório atual
            os.path.join(aqui, nome),                # ao lado do coleta.py
            os.path.join(aqui, "..", nome),          # um nível acima
            os.path.join(os.getcwd(), nome),         # diretório de trabalho
        ]
    validos = set(UNIDADES.keys())
    for cam in candidatos_caminho:
        try:
            with open(cam, encoding="utf-8") as f:
                numeros: list[str] = []
                orgaos_manuais: dict[str, list[str]] = {}
                for linha in f:
                    linha = linha.strip()
                    if not linha or linha.startswith("#"):
                        continue
                    m = RX_NUM_PROCESSO.search(linha)
                    if not m:
                        continue
                    numero = m.group(0)
                    numeros.append(numero)
                    # Parte após "=" (ou ":") lista os órgãos a atribuir manualmente.
                    if "=" in linha or ":" in linha:
                        depois = re.split(r"[=:]", linha, maxsplit=1)[1]
                        siglas = [s.strip().upper() for s in re.split(r"[,;/\s]+", depois) if s.strip()]
                        siglas = [s for s in siglas if s in validos]
                        if siglas:
                            orgaos_manuais[numero] = siglas
            if numeros:
                log.info("Acompanhados: %d processos lidos de %s (%d com órgão manual)",
                         len(numeros), cam, len(orgaos_manuais))
                return numeros, orgaos_manuais
        except OSError:
            continue
    log.warning("Acompanhados: ARQUIVO NÃO ENCONTRADO em nenhum caminho testado "
                "(%s) — usando lista embutida (%d processos, só os órgãos manuais embutidos). "
                "Coloque 'Processos acompanhados.txt' na raiz do repositório.",
                ", ".join(candidatos_caminho), len(_GARANTIDOS_FALLBACK))
    return _GARANTIDOS_FALLBACK, _ORGAOS_MANUAIS_FALLBACK


PROCESSOS_GARANTIDOS = _GARANTIDOS_FALLBACK  # substituído em tempo de execução

PESQUISA_HEADERS = {"Accept": "application/json", "Referer": "https://pesquisa.apps.tcu.gov.br/"}
# ---------------------------------------------------------------------------

# Unidades jurisdicionadas monitoradas. O casamento é sobre o campo que o
# PRÓPRIO TCU declara — não é heurística sobre o texto do assunto.
UNIDADES: dict[str, dict[str, Any]] = {
    "MPO": {
        "nome": "Ministério do Planejamento e Orçamento",
        "padroes": [
            r"minist[eé]rio do planejamento e or[cç]amento",
            r"minist[eé]rio do planejamento, or[cç]amento e gest[aã]o",
            r"\bmpo\b",
        ],
    },
    "AECI": {
        "nome": "Assessoria Especial de Controle Interno do MPO",
        "padroes": [
            r"assessoria especial de controle interno do minist[eé]rio do planejamento",
            r"\baeci\b",
        ],
    },
    "SE": {
        "nome": "Secretaria-Executiva do MPO",
        "padroes": [
            r"secretaria-?executiva do minist[eé]rio do planejamento",
        ],
    },
    "SOF": {"nome": "Secretaria de Orçamento Federal",
            "padroes": [r"secretaria de or[cç]amento federal", r"\bsof\b"]},
    "SEPLAN": {"nome": "Secretaria Nacional de Planejamento",
               "padroes": [r"secretaria nacional de planejamento", r"\bseplan\b"]},
    "SMA": {"nome": "Secretaria de Monitoramento e Avaliação",
            "padroes": [r"secretaria (nacional )?de monitoramento e avalia[cç][aã]o", r"\bsma\b"]},
    "SEST": {"nome": "Secretaria de Coordenação e Governança das Empresas Estatais",
             "padroes": [r"secretaria de coordena[cç][aã]o e governan[cç]a das empresas estatais", r"\bsest\b"]},
}

# Timeout por requisição: (conexão, leitura). 15s de leitura é folgado para uma
# API que responde em 1-2s; o valor antigo (90s) fazia uma única requisição
# lenta segurar a coleta por um minuto e meio, e centenas delas estouravam o
# limite do GitHub.
TIMEOUT = (10, 20)

# Teto de tempo para a fase de enriquecimento por detalhe. Ela é opcional (a
# captura principal não depende dela), então recebe um orçamento fixo: o que
# não couber fica para a próxima coleta.
ENRIQUECIMENTO_MINUTOS = 8

# =========================================================================== #
# UTILIDADES
# =========================================================================== #


def normalizar(texto: Any) -> str:
    if not texto:
        return ""
    t = str(texto)
    # A Pesquisa destaca os termos buscados com <em>...</em> dentro dos próprios
    # valores (nome de unidade, assunto). Sem remover, "SOF/MPO - <em>Secretaria</em>"
    # entra sujo e pode furar o casamento de órgão.
    t = re.sub(r"</?em>", "", t)
    t = unicodedata.normalize("NFKD", t)
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", t).lower().strip()


def limpar_html(texto: Any) -> str:
    """Remove o realce <em> que a API insere nos valores."""
    return re.sub(r"</?em>", "", str(texto or "")).strip()


RX_UNIDADES = {s: [re.compile(p) for p in c["padroes"]] for s, c in UNIDADES.items()}


def orgaos_em(texto: str | None) -> list[str]:
    """
    Casa órgãos por UNIDADE. A lista de UJs vem separada por ';' — avalio cada
    uma isolada para não misturar. AECI e SE contêm "Ministério do Planejamento
    e Orçamento" no nome, então numa mesma unidade elas têm precedência sobre o
    MPO: uma UJ é a Assessoria de Controle Interno OU o Ministério, não os dois.
    """
    achados: set[str] = set()
    for parte in re.split(r"[;\n]", texto or ""):
        n = normalizar(parte)
        if not n:
            continue
        casaram = [s for s, rxs in RX_UNIDADES.items() if any(rx.search(n) for rx in rxs)]
        if ("AECI" in casaram or "SE" in casaram) and "MPO" in casaram:
            casaram.remove("MPO")  # a UJ específica prevalece sobre o guarda-chuva
        achados.update(casaram)
    return sorted(achados)


def so_digitos(numero: Any) -> str:
    return re.sub(r"\D", "", str(numero or ""))


def formatar_processo(numero: Any) -> str:
    d = so_digitos(numero)
    return f"{d[:3]}.{d[3:6]}/{d[6:10]}-{d[10]}" if len(d) == 11 else str(numero or "").strip()


def parse_data(valor: Any) -> datetime | None:
    if not valor:
        return None
    t = str(valor).strip()
    for f in (lambda s: datetime.fromisoformat(s.replace("Z", "+00:00")),
              lambda s: datetime.strptime(s, "%d/%m/%Y"),
              lambda s: datetime.strptime(s, "%Y-%m-%d")):
        try:
            d = f(t)
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            continue
    return None


def iso(d: datetime | None) -> str | None:
    return d.isoformat() if d else None


def sessao_http() -> requests.Session:
    s = requests.Session()
    s.mount("https://", HTTPAdapter(max_retries=Retry(
        total=4, backoff_factor=1.5, status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "POST"]), raise_on_status=False)))
    s.headers.update({"Accept": "application/json",
                      "User-Agent": "painel-mpo/2.0 (monitoramento de dados abertos)"})
    return s


# =========================================================================== #
# FONTE 1 — BTCU
# =========================================================================== #

# Um processo aparece em várias roupagens ao longo do boletim. Exigir "número no
# começo da linha seguido de hífen" perde todas as relações, que é onde os
# acórdãos são publicados em lote.
RX_PROCESSO = re.compile(
    r"^\s*(?:\d{1,3}\s*[.)]\s*)?"
    r"(?:(?:Processo|Anexo|Apenso|Apensos?)\s*:?\s*)?"
    r"(?:TC[-\s]\s*)?"
    r"(\d{3}\.\d{3}/\d{4}-\d)\s*-?\s*", re.M)

RX_CAMPO = re.compile(
    r"(Natureza|Unidade [Jj]urisdicionada|[ÓO]rg[ãa]o/Entidade/Unidade|[ÓO]rg[ãa]o/Entidade|"
    r"Respons[áa]ve(?:l|is)|Interessad[oa]s?|Representa[çc][ãa]o legal|Recorrentes?|"
    r"Embargantes?|Representante|Solicitante|Exerc[íi]cio|Revisor|Advogad[oa]s?|"
    r"Interesse em sustenta[çc][ãa]o oral)\s*:")

RX_RELATOR = re.compile(
    r"^\s*(?:Ministr[oa]|MINISTR[OA])(?:[-\s]Substitut[oa]|[-\s]SUBSTITUT[OA])?\s+"
    r"([A-ZÁÂÃÉÊÍÓÔÕÚÇ][A-Za-zÁÂÃÉÊÍÓÔÕÚÇáâãéêíóôõúç\s.]{4,60})\s*$")
RX_COLEGIADO = re.compile(r"PAUTA (?:DO|DA) (PLEN[ÁA]RIO|PRIMEIRA C[ÂA]MARA|SEGUNDA C[ÂA]MARA)")
RX_SESSAO = re.compile(r"Sess[ãa]o\s+\w+\s+de\s+(\d{2}/\d{2}/\d{4})")
RX_SECAO = re.compile(r"^\s*(PAUTAS?|ATAS?|DESPACHOS DE AUTORIDADES|EDITAIS|"
                      r"ACORD[ÃA]OS|DELIBERA[ÇC][ÕO]ES)\s*$", re.I)
RX_ACORDAO = re.compile(
    r"AC[ÓO]RD[ÃA]O\s+N?[ºo°]?\s*([\d.]+)\s*/\s*(\d{4})\s*[-–]\s*TCU\s*[-–]\s*"
    r"(Plen[áa]rio|Primeira C[âa]mara|Segunda C[âa]mara|1[ªa] C[âa]mara|2[ªa] C[âa]mara)", re.I)
RX_RUIDO = re.compile(
    r"(Para verificar as assinaturas.*?\d{8}\.|BTCU Deliberações.*?\d{4}\s+\d+|"
    r"CODMATERIA=\d+|A presente pauta pode.*?RITCU\)\.|"
    r"As transmiss[õo]es das sess[õo]es.*?sessoes/\.)", re.S)

FASES = {
    "pauta": "Incluído em pauta",
    "ata": "Julgado",
    "despacho": "Despacho do relator",
    "edital": "Edital publicado",
    "indefinido": "Movimentação no boletim",
}


def _secao(titulo: str) -> str:
    t = normalizar(titulo)
    if t.startswith("pauta"):
        return "pauta"
    if t.startswith("ata") or "acorda" in t or "delibera" in t:
        return "ata"
    if "despacho" in t:
        return "despacho"
    if "edital" in t:
        return "edital"
    return "indefinido"


def _campo(bloco: str, rotulos: tuple[str, ...]) -> str | None:
    for rot in rotulos:
        m = re.search(rot + r"\s*:\s*(.+)", bloco, re.S)
        if not m:
            continue
        resto = m.group(1)
        fim = RX_CAMPO.search(resto)
        v = re.sub(r"\s+", " ", (resto[: fim.start()] if fim else resto)).strip().rstrip(".").strip()
        if v and normalizar(v) not in {"nao ha", "nao consta"}:
            return v
    return None


def ler_btcu(sessao: requests.Session, id_edicao: int) -> str | None:
    try:
        r = sessao.get(BTCU_URL.format(id=id_edicao), timeout=TIMEOUT)
        if r.status_code != 200 or not r.content[:5].startswith(b"%PDF"):
            return None
    except requests.exceptions.RequestException:
        return None
    try:
        from pypdf import PdfReader
    except ImportError:
        raise SystemExit(
            "\nFALTA DEPENDÊNCIA: pypdf\n"
            "As edições do boletim são PDF. Instale com:  pip install pypdf\n"
            "e confirme que 'pypdf' está no requirements.txt do repositório.\n")
    try:
        return "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(r.content)).pages)
    except Exception as exc:
        log.warning("Edição %s ilegível: %s", id_edicao, exc)
        return None


def extrair_movimentacoes(texto: str, id_edicao: int) -> list[dict]:
    """Uma movimentação por aparição de processo de interesse no boletim."""
    texto = re.sub(r"[ \t]+", " ", RX_RUIDO.sub(" ", texto))
    colegiado = data_sessao = relator = None
    secao, acordao = "indefinido", None
    saida: list[dict] = []
    buffer: list[str] = []
    numero: str | None = None

    def fechar() -> None:
        nonlocal buffer, numero
        if not numero:
            buffer = []
            return
        bloco = " ".join(buffer)
        unidade = _campo(bloco, (r"Unidade [Jj]urisdicionada",
                                 r"[ÓO]rg[ãa]o/Entidade/Unidade", r"[ÓO]rg[ãa]o/Entidade"))
        interessados = _campo(bloco, (r"Interessad[oa]s?",))
        na_unidade = orgaos_em(unidade)
        orgaos = na_unidade or orgaos_em(interessados)
        if orgaos:
            corte = RX_CAMPO.search(bloco)
            assunto = (bloco[: corte.start()] if corte else bloco).strip().rstrip(".")
            saida.append({
                "processo": numero,
                "orgaos": orgaos,
                "vinculo": ("unidade jurisdicionada" if na_unidade else "interessado"),
                "unidades": [u.strip() for u in (unidade or "").split(";") if u.strip()],
                "assunto": assunto or None,
                "natureza": _campo(bloco, (r"Natureza",)),
                "relator": relator,
                "colegiado": colegiado,
                "fase": FASES[secao],
                "acordao": acordao if secao == "ata" else None,
                "data": iso(parse_data(data_sessao)),
                "edicao": id_edicao,
            })
        buffer = []
        numero = None

    for linha in texto.split("\n"):
        if m := RX_SECAO.match(linha):
            fechar()
            secao = _secao(m.group(1))
            continue
        # Só é cabeçalho se ABRE a linha: um acórdão citado dentro do texto de um
        # monitoramento é referência, não a decisão deste processo.
        if m := RX_ACORDAO.match(linha.strip()):
            fechar()
            acordao = f"{m.group(1)}/{m.group(2)}"
            if secao == "indefinido":
                secao = "ata"
            continue
        if m := RX_COLEGIADO.search(linha):
            fechar()
            colegiado, secao = m.group(1).title().replace("Camara", "Câmara"), "pauta"
            continue
        if m := RX_SESSAO.search(linha):
            data_sessao = m.group(1)
            continue
        if m := RX_RELATOR.match(linha):
            fechar()
            relator = m.group(1).strip().title()
            continue
        if m := RX_PROCESSO.match(linha):
            fechar()
            numero = m.group(1)
            buffer = [linha[m.end():]]
            continue
        if numero is not None:
            buffer.append(linha)

    fechar()
    return saida


def varrer_btcu(sessao: requests.Session, ancora: int, maximo: int) -> tuple[list[dict], int]:
    teto = max(ancora, BTCU_ANCORA) + int((date.today() - BTCU_DATA_ANCORA).days * 1.1) + 40
    log.info("BTCU: varrendo de %d até no máximo %d", ancora, teto)

    movs: list[dict] = []
    misses, lidas, maior, atual = 0, 0, ancora, ancora
    while misses < BTCU_MISSES and lidas < maximo and atual <= teto:
        texto = ler_btcu(sessao, atual)
        if texto is None:
            misses += 1
        else:
            misses, lidas, maior = 0, lidas + 1, max(maior, atual)
            achados = extrair_movimentacoes(texto, atual)
            if achados:
                log.info("Edição %d: %d movimentações de interesse", atual, len(achados))
            movs.extend(achados)
        atual += 1
    log.info("BTCU: %d edições lidas, %d movimentações, âncora em %d", lidas, len(movs), maior)
    return movs, maior


# =========================================================================== #
# FONTE 2 — Pesquisa Integrada (a configurar)
# =========================================================================== #


# Movimentação da Pesquisa: "DD/MM/AAAA - HH:MM:SS - texto livre"
RX_MOV = re.compile(r"^\s*(\d{2}/\d{2}/\d{4})\s*-\s*[\d:]+\s*-\s*(.+)$")
# Acórdão dentro do título de uma peça: "Acórdão Nº 7615/2020-TCU-Primeira Câmara"
RX_PECA_ACORDAO = re.compile(r"AC[ÓO]RD[ÃA]O\s+N?[ºo°]?\s*([\d.]+)/(\d{4})\s*-\s*TCU\s*-\s*"
                             r"([\w\s]+?C[âa]mara|Plen[áa]rio)", re.I)


def _movimentacoes_pesquisa(brutas: list, pecas: list) -> list[dict]:
    """Converte as MOVIMENTACOES (texto) e localiza acórdãos entre as PECAS."""
    movs = []
    for linha in brutas or []:
        m = RX_MOV.match(str(linha))
        if m:
            movs.append({"data": iso(parse_data(m.group(1))), "descricao": m.group(2).strip(),
                         "fase": None, "acordao": None})
    for pe in pecas or []:
        titulo = pe.get("TITULO") or pe.get("ASSUNTO") or ""
        m = RX_PECA_ACORDAO.search(titulo)
        if m:
            movs.append({
                "data": iso(parse_data((pe.get("DTRELEVANCIA") or "")[:10])),
                "descricao": f"Acórdão {m.group(1)}/{m.group(2)} — {m.group(3).strip()}",
                "fase": "Julgado", "acordao": f"{m.group(1)}/{m.group(2)}",
            })
    movs.sort(key=lambda x: parse_data(x["data"]) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return movs


def _campos_pesquisa(it: dict) -> dict:
    """Mapeia um documento da Pesquisa Integrada. Nomes REAIS confirmados na resposta."""
    unidades = it.get("UNIDADESJURISDICIONADAS") or []
    if isinstance(unidades, str):
        unidades = [unidades]
    unidades = [limpar_html(u) for u in unidades if u and str(u).strip()]

    # Órgãos/Entidades FISCALIZADOS: em fiscalizações conjuntas, o processo é
    # atribuído ao órgão PRINCIPAL (muitas vezes o Ministério da Fazenda), e o
    # MPO e suas secretarias entram como co-fiscalizados. Esse campo — que a
    # página do processo mostra como "Órgãos/Entidades fiscalizados" — nem sempre
    # aparece na listagem; tentamos vários nomes prováveis. Ser fiscalizado é
    # vínculo de UNIDADE (não mero interesse): o órgão é objeto da fiscalização.
    fiscalizados = (it.get("ORGAOSFISCALIZADOS") or it.get("ENTIDADESFISCALIZADAS")
                    or it.get("FISCALIZADOS") or it.get("ORGAOS") or [])
    if isinstance(fiscalizados, str):
        fiscalizados = [fiscalizados]
    fiscalizados = [limpar_html(f) for f in fiscalizados if f and str(f).strip()]
    # Unidades = jurisdicionadas + fiscalizadas (ambas geram vínculo de unidade).
    unidades_todas = list(dict.fromkeys(unidades + fiscalizados))
    texto_uj = " ; ".join(unidades_todas)

    # Além da unidade jurisdicionada, um processo pode ter órgãos do MPO como
    # INTERESSADOS — ex.: a Assessoria de Controle Interno ou a Secretaria-
    # Executiva do MPO. A busca em massa costuma vir SEM esse campo (vem vazio);
    # nesse caso, o vínculo desses órgãos aparece no TEXTO das movimentações
    # ("... em nome de Secretaria-Executiva do Ministério do Planejamento..."),
    # de onde também os extraímos.
    interessados = (it.get("INTERESSADOS") or it.get("INTERESSADO")
                    or it.get("PARTES") or [])
    if isinstance(interessados, str):
        interessados = [interessados]
    interessados = [limpar_html(i) for i in interessados if i and str(i).strip()]

    responsaveis = it.get("RESPONSAVEIS") or []
    if isinstance(responsaveis, str):
        responsaveis = [responsaveis]
    responsaveis = [limpar_html(r) for r in responsaveis if r and str(r).strip()]

    movs_brutas = it.get("MOVIMENTACOES") or []
    texto_movs = " ; ".join(str(m) for m in movs_brutas)

    texto_int = " ; ".join(interessados + responsaveis)

    orgaos_uj = set(orgaos_em(texto_uj))
    orgaos_int = set(orgaos_em(texto_int))
    # AECI e SE também valem quando citadas nas movimentações (padrão comum:
    # comunicações "em nome de" essas unidades). Só essas duas, para não capturar
    # menções incidentais de outros órgãos no corpo do andamento.
    orgaos_mov = {s for s in ("AECI", "SE") if s in orgaos_em(texto_movs)}
    orgaos_int |= orgaos_mov

    orgaos = sorted(orgaos_uj | orgaos_int)
    vinculo = "unidade" if orgaos_uj else ("interessado" if orgaos_int else None)

    pecas = it.get("PECAS") or []
    movs = _movimentacoes_pesquisa(it.get("MOVIMENTACOES"), pecas)
    ultima = movs[0] if movs else None
    acordao = next((m["acordao"] for m in movs if m.get("acordao")), None)

    # Unidade responsável por agir e Representante(s) do MP junto ao TCU. Nomes
    # de campo CONFIRMADos na resposta real do endpoint de detalhe:
    #   UNIDADERESPONSAVELPORAGIR (texto) e REPRESENTANTESMPTCU (lista).
    # Não vêm na busca em massa — só no detalhe por número. Ficam vazios se
    # ausentes (o painel oculta os gráficos correspondentes).
    unidade_tecnica = limpar_html(
        it.get("UNIDADERESPONSAVELPORAGIR") or it.get("UNIDADERESPONSAVELTECNICA")
        or it.get("UNIDADETECNICA") or "") or None
    # O nome vem longo ("AudFiscal Unidade de Auditoria Especializada em..."):
    # para o gráfico, fica a sigla/primeira palavra se o restante for a descrição.
    if unidade_tecnica:
        m_sigla = re.match(r"^([A-Za-zÀ-ÿ]{3,}(?:\d+)?)\s+Unidade\b", unidade_tecnica)
        if m_sigla:
            unidade_tecnica = m_sigla.group(1)
    rep = it.get("REPRESENTANTESMPTCU") or it.get("REPRESENTANTEMPTCU") or it.get("REPRESENTANTEMP")
    if isinstance(rep, list):
        rep = ", ".join(limpar_html(x) for x in rep if x and str(x).strip())
    representante_mp = limpar_html(rep or "") or None

    return {
        "processo": formatar_processo(it.get("NUMEROFORMATADO") or it.get("PROC")),
        "codigo": it.get("CODIGO"),
        "estado": it.get("ESTADO"),
        "relator": limpar_html(it.get("RELATOR")) or None,
        "assunto": limpar_html(it.get("ASSUNTO") or it.get("TITULOCOMPLETO")) or None,
        "natureza": limpar_html(it.get("TIPO")) or None,
        "unidade_tecnica": unidade_tecnica,
        "representante_mp": representante_mp,
        "unidades": unidades_todas,
        "interessados": interessados,
        "orgaos": orgaos,
        "orgaos_unidade": sorted(orgaos_uj),
        "orgaos_interessado": sorted(orgaos_int - orgaos_uj),
        "vinculo": vinculo,
        "movimentacoes_pesquisa": movs,
        "ultima_pesquisa": ultima,
        "acordao": acordao,
        "url_push": it.get("URLSISTEMAPUSH"),
    }


def _uma_consulta(sessao: requests.Session, termo: str, filtro: str, rotulo: str,
                  vistos: dict[str, dict], orgao_alvo: str | None = None,
                  acompanhados: set[str] | None = None) -> bool:
    """
    Executa uma consulta paginada e acumula em `vistos`. Devolve se respondeu.

    `orgao_alvo`: quando a busca é por um termo que É o nome de um órgão do MPO
    (ex.: busca pela SMA), o processo que casa TEM vínculo com esse órgão, mesmo
    que o campo onde a SMA aparece não venha na listagem em massa. Nesse caso,
    atribuímos o órgão-alvo em vez de descartar o processo por "sem órgão".

    `acompanhados`: números que estão na lista de acompanhados. Um processo dessa
    lista NUNCA é descartado, mesmo sem órgão reconhecido — ele é relevante por
    decisão do usuário, e a marcação manual o classificará depois.
    """
    acompanhados = acompanhados or set()
    inicio = 0
    respondeu = False
    for _ in range(PESQUISA_MAX_PAGINAS):
        params = {"termo": termo, "ordenacao": PESQUISA_ORDENACAO,
                  "quantidade": PESQUISA_QUANTIDADE, "inicio": inicio}
        if filtro:
            params["filtro"] = filtro
        # Tenta a página algumas vezes antes de desistir. Um timeout pontual não
        # deve abandonar a consulta inteira — foi o que fez processos da SOF e do
        # Monitoramento ficarem de fora quando o TCU respondeu devagar num dia.
        dados = None
        for tentativa in range(3):
            try:
                r = sessao.get(PESQUISA_BASE, params=params, headers=PESQUISA_HEADERS, timeout=TIMEOUT)
                r.raise_for_status()
                dados = r.json()
                break
            except (requests.exceptions.RequestException, ValueError) as exc:
                if tentativa == 2:
                    log.warning("Pesquisa (%s, início %d): %s (desistindo após 3 tentativas)",
                                rotulo[:34], inicio, exc)
                else:
                    log.info("Pesquisa (%s, início %d): tentativa %d falhou, repetindo",
                             rotulo[:34], inicio, tentativa + 1)
        if dados is None:
            break
        respondeu = True
        itens = dados if isinstance(dados, list) else (
            dados.get("documentos") or dados.get("items") or dados.get("resultado")
            or dados.get("content") or dados.get("hits") or [])
        if not itens:
            break
        for it in itens:
            campo = _campos_pesquisa(it)
            if not campo["processo"]:
                continue
            # Quando a busca é pelo nome de um órgão específico (orgao_alvo), o
            # casamento já prova o vínculo, mesmo que a listagem resumida não
            # traga o campo onde o órgão aparece. Atribuímos o órgão então.
            if orgao_alvo and orgao_alvo not in campo["orgaos"]:
                # Confirma que o texto do órgão realmente está no documento (a
                # busca do TCU pode casar por relevância; conferimos no que veio).
                doc_texto = normalizar(json.dumps(it, ensure_ascii=False))
                if any(rx.search(doc_texto) for rx in RX_UNIDADES[orgao_alvo]):
                    campo["orgaos"] = sorted(set(campo["orgaos"]) | {orgao_alvo})
                    if orgao_alvo not in (campo.get("orgaos_unidade") or []):
                        campo["orgaos_interessado"] = sorted(
                            set(campo.get("orgaos_interessado") or []) | {orgao_alvo})
                    if not campo.get("vinculo"):
                        campo["vinculo"] = "interessado"
            # Descarta processo sem órgão do MPO — EXCETO se ele está na lista de
            # acompanhados, caso em que entra de qualquer forma (a marcação manual
            # o classifica depois). Sem essa exceção, um acompanhado que a busca
            # traz sem órgão reconhecido seria jogado fora aqui e sumiria.
            if not campo["orgaos"] and campo["processo"] not in acompanhados:
                continue
            ja = vistos.get(campo["processo"])
            if ja:
                ja["orgaos"] = sorted(set(ja["orgaos"]) | set(campo["orgaos"]))
                ja["orgaos_interessado"] = sorted(
                    set(ja.get("orgaos_interessado") or []) | set(campo.get("orgaos_interessado") or []))
            else:
                vistos[campo["processo"]] = campo
        if len(itens) < PESQUISA_QUANTIDADE:
            break
        inicio += PESQUISA_QUANTIDADE
    return respondeu


def buscar_por_numero(sessao: requests.Session, numero: str) -> dict | None:
    """Busca um processo específico pelo número. Rede de segurança para os que
    o filtro de unidade não captura. Usa o endpoint `documento` (completo), que
    traz unidade responsável, representante do MPTCU e órgãos fiscalizados —
    campos que o `documentosResumidos` omite."""
    proc_id = so_digitos(numero)
    for endpoint in (PESQUISA_DETALHE, PESQUISA_BASE):
        for termo in (numero, proc_id):
            try:
                params = {"termo": termo, "ordenacao": PESQUISA_ORDENACAO,
                          "quantidade": 5, "inicio": 0}
                r = sessao.get(endpoint, params=params, headers=PESQUISA_HEADERS, timeout=TIMEOUT)
                r.raise_for_status()
                d = r.json()
                itens = d.get("documentos") if isinstance(d, dict) else d
            except (requests.exceptions.RequestException, ValueError):
                continue
            for it in (itens or []):
                campo = _campos_pesquisa(it)
                if so_digitos(campo["processo"]) == proc_id:
                    return campo
    return None


def enriquecer_detalhe(sessao: requests.Session, campo: dict) -> bool:
    """
    Busca o detalhe do processo para obter INTERESSADOS e RESPONSAVEIS, que a
    busca em massa não traz (vêm vazios). É a via que finalmente captura AECI, SE
    e os órgãos do MPO que aparecem só como interessados — o vínculo que o
    Conecta-TCU mostra atrás de login, mas que também existe no detalhe público.

    Devolve True se conseguiu reclassificar os órgãos do processo.
    """
    proc_id = so_digitos(campo["processo"])
    if not proc_id:
        return False
    numero_fmt = campo["processo"]  # ex.: "017.191/2026-2"

    # Estratégias de detalhe, em ordem de preferência. O endpoint `documento`
    # (singular) com termo=NÚMERO devolve o registro COMPLETO — com
    # UNIDADERESPONSAVELPORAGIR, REPRESENTANTESMPTCU e os órgãos fiscalizados —,
    # ao contrário do `documentosResumidos`, que traz a versão enxuta SEM esses
    # campos. Foi a URL /documento?termo=017.191/2026-2 que revelou tudo isso.
    def _via_documento_termo():
        r = sessao.get(PESQUISA_DETALHE,
                       params={"termo": numero_fmt, "ordenacao": PESQUISA_ORDENACAO,
                               "quantidade": 3, "inicio": 0},
                       headers=PESQUISA_HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        d = r.json()
        itens = d.get("documentos") if isinstance(d, dict) else d
        for it in (itens or []):
            if so_digitos(it.get("NUMEROFORMATADO") or it.get("PROC")) == proc_id:
                return it
        return None

    def _via_busca_numero():
        r = sessao.get(PESQUISA_BASE,
                       params={"termo": numero_fmt, "quantidade": 3, "inicio": 0},
                       headers=PESQUISA_HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        for it in (r.json().get("documentos") or []):
            if so_digitos(it.get("NUMEROFORMATADO") or it.get("PROC")) == proc_id:
                return it
        return None

    def _via_documento_key():
        r = sessao.get(PESQUISA_DETALHE, params={"key": campo.get("codigo") or proc_id},
                       headers=PESQUISA_HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        d = r.json()
        if isinstance(d, dict):
            d = d.get("documento") or d.get("documentos") or d
        return d[0] if isinstance(d, list) and d else (d if isinstance(d, dict) else None)

    doc = None
    for estrategia in (_via_documento_termo, _via_busca_numero, _via_documento_key):
        try:
            doc = estrategia()
            if doc:
                break
        except (requests.exceptions.RequestException, ValueError):
            continue
    if isinstance(doc, dict):
        detalhado = _campos_pesquisa(doc)
        # Reclassifica os órgãos: o detalhe pode revelar AECI/SE/etc como
        # interessados que a listagem resumida não mostrava.
        antes = set(campo.get("orgaos") or [])
        depois = set(detalhado.get("orgaos") or []) | antes
        if depois:
            campo["orgaos"] = sorted(depois)
            campo["orgaos_unidade"] = sorted(set(campo.get("orgaos_unidade") or [])
                                             | set(detalhado.get("orgaos_unidade") or []))
            campo["orgaos_interessado"] = sorted(set(campo.get("orgaos_interessado") or [])
                                                 | set(detalhado.get("orgaos_interessado") or []))
            if detalhado.get("interessados") and not campo.get("interessados"):
                campo["interessados"] = detalhado["interessados"]
            # Vínculo: unidade prevalece; senão interessado.
            if campo.get("orgaos_unidade"):
                campo["vinculo"] = "unidade"
            elif campo.get("orgaos_interessado"):
                campo["vinculo"] = campo.get("vinculo") or "interessado"
        # Preenche o que faltava. unidade_tecnica e representante_mp SÓ vêm no
        # detalhe (a busca em massa não os traz), então é aqui que eles entram.
        for k in ("movimentacoes_pesquisa", "ultima_pesquisa", "acordao",
                  "relator", "assunto", "natureza", "estado",
                  "unidade_tecnica", "representante_mp"):
            if detalhado.get(k) and not campo.get(k):
                campo[k] = detalhado[k]
        return bool(depois - antes)
    return False


def consultar_pesquisa(sessao: requests.Session, garantidos: list[str] | None = None,
                       orgaos_manuais: dict[str, list[str]] | None = None) -> list[dict]:
    """
    Descobre os processos do MPO por três caminhos complementares:
      1. filtro estruturado por unidade (várias grafias, inclusive as antigas);
      2. busca por termo livre (pega grafias que o filtro exato perde);
      3. busca direta pelos números garantidos (rede de segurança).
    Depois enriquece cada um com o detalhe. Por fim, aplica os órgãos marcados
    MANUALMENTE no arquivo de acompanhados — para processos cujo vínculo com o
    MPO a API não expõe (ex.: órgão fiscalizado em fiscalização conjunta).
    """
    vistos: dict[str, dict] = {}
    houve_resposta = False
    garantidos = garantidos if garantidos is not None else PROCESSOS_GARANTIDOS
    orgaos_manuais = orgaos_manuais or {}
    acomp = set(garantidos)  # nunca descartar um acompanhado, mesmo sem órgão

    for filtro in PESQUISA_UNIDADES:
        if _uma_consulta(sessao, "*", filtro, filtro.split('("')[-1], vistos, acompanhados=acomp):
            houve_resposta = True
    log.info("Após filtro por unidade: %d processos", len(vistos))

    for filtro in PESQUISA_INTERESSADOS:
        if _uma_consulta(sessao, "*", filtro, "int " + filtro.split('("')[-1], vistos, acompanhados=acomp):
            houve_resposta = True
    log.info("Após filtro por interessado: %d processos", len(vistos))

    # Cada termo de busca corresponde a um órgão: quando a busca casa, o vínculo
    # com esse órgão está provado, mesmo que a listagem não exponha o campo.
    termo_orgao = {
        '"Ministério do Planejamento e Orçamento"': "MPO",
        '"Ministerio do Planejamento e Orcamento"': "MPO",
        '"Secretaria de Orçamento Federal"': "SOF",
        '"Secretaria Nacional de Planejamento"': "SEPLAN",
        '"Monitoramento e Avaliação de Políticas Públicas"': "SMA",
        '"Assessoria Especial de Controle Interno do Ministério do Planejamento e Orçamento"': "AECI",
        '"Secretaria-Executiva do Ministério do Planejamento e Orçamento"': "SE",
    }
    for termo in PESQUISA_TERMOS:
        alvo = termo_orgao.get(termo)
        if _uma_consulta(sessao, termo, "", "termo " + termo, vistos, orgao_alvo=alvo, acompanhados=acomp):
            houve_resposta = True
    log.info("Após busca por termo livre: %d processos", len(vistos))

    for numero in garantidos:
        if numero in vistos:
            vistos[numero]["garantido"] = True
            continue
        campo = buscar_por_numero(sessao, numero)
        if campo:
            campo["garantido"] = True
            if not campo.get("orgaos"):
                campo["vinculo"] = campo.get("vinculo") or "acompanhado"
            vistos[numero] = campo
            log.info("Garantido recuperado: %s (órgãos: %s)",
                     numero, campo.get("orgaos") or "nenhum reconhecido")
        elif numero in orgaos_manuais:
            # A busca não devolveu o processo, MAS ele tem órgãos marcados à mão.
            # Criamos o registro mínimo a partir do arquivo, para que ele apareça
            # no painel de qualquer forma — a marcação manual é a fonte da verdade
            # para casos que a API não expõe (fiscalização conjunta).
            vistos[numero] = {
                "processo": numero, "codigo": None, "estado": "Aberto",
                "relator": None, "assunto": None, "natureza": None,
                "unidades": [], "interessados": [], "orgaos": [],
                "orgaos_unidade": [], "orgaos_interessado": [], "vinculo": None,
                "movimentacoes_pesquisa": [], "ultima_pesquisa": None,
                "acordao": None, "url_push": None, "garantido": True,
            }
            log.info("Garantido criado do arquivo (busca não retornou): %s", numero)
        else:
            log.warning("Garantido NÃO encontrado na base: %s", numero)

    # Enriquecimento por detalhe: a busca em massa não traz INTERESSADOS nem
    # RESPONSAVEIS (vêm vazios), então AECI, SE e órgãos do MPO que só constam
    # como interessados ficam invisíveis. Buscar o detalhe de cada processo
    # revela esse vínculo — é o mesmo dado que o Conecta-TCU mostra atrás de
    # login. Custa uma requisição por processo; como são dezenas (não a base
    # inteira), o custo é aceitável numa execução que roda de madrugada.
    # Enriquecimento por detalhe — OPCIONAL e com ORÇAMENTO DE TEMPO RÍGIDO.
    # Buscar o detalhe revela interessados (AECI/SE) que a listagem não traz, mas
    # é uma requisição por processo: se o endpoint do TCU responde devagar, o
    # total estoura o limite do GitHub (foi o que aconteceu — 5h30 e cancelado).
    # Por isso: (1) só enriquece quem PODE ganhar algo — processos ainda sem
    # órgão do MPO reconhecido, ou garantidos; (2) para assim que o orçamento de
    # tempo acaba, seguindo com o que já tem. A captura por unidade/termo já
    # cobre a maioria; o enriquecimento é o reforço, não a espinha dorsal.
    # Candidatos ao enriquecimento: (1) garantidos e sem-órgão, que podem ganhar
    # classificação de órgão; (2) processos ABERTOS, para obter unidade
    # responsável e representante do MPTCU, que só vêm no detalhe. Ordem: os que
    # podem ganhar órgão primeiro (mais importante), depois os abertos para os
    # campos extras. O orçamento de tempo protege contra travamento — o que não
    # couber fica sem esses campos, mas nada quebra.
    def _prioridade(c):
        if c.get("garantido"):
            return 0
        if not c.get("orgaos"):
            return 1
        return 2  # aberto, só para unidade/representante
    candidatos = sorted(
        (c for c in vistos.values()
         if not c.get("orgaos") or c.get("garantido")
         or str(c.get("estado") or "").lower() == "aberto"),
        key=_prioridade,
    )
    orcamento = timedelta(minutes=ENRIQUECIMENTO_MINUTOS)
    inicio_enr = datetime.now(timezone.utc)
    log.info("Enriquecendo até %d processos (orçamento de %d min)",
             len(candidatos), ENRIQUECIMENTO_MINUTOS)
    revelados = 0
    processados = 0
    for campo in candidatos:
        if datetime.now(timezone.utc) - inicio_enr > orcamento:
            log.warning("Orçamento de enriquecimento (%d min) esgotado em %d/%d; "
                        "seguindo com o que há.", ENRIQUECIMENTO_MINUTOS,
                        processados, len(candidatos))
            break
        try:
            if enriquecer_detalhe(sessao, campo):
                revelados += 1
        except Exception:
            pass
        processados += 1
        if processados % 25 == 0:
            log.info("  ... %d/%d enriquecidos", processados, len(candidatos))
    log.info("Detalhe: %d de %d candidatos ganharam órgão novo", revelados, processados)

    # Órgãos marcados MANUALMENTE no arquivo (número = MPO, SMA). Palavra final:
    # para processos cujo vínculo a API não expõe, é a única fonte confiável.
    # Marca como unidade, pois em fiscalização conjunta o órgão é objeto do
    # trabalho — não mero interessado.
    aplicados = 0
    for numero, siglas in orgaos_manuais.items():
        campo = vistos.get(numero)
        if not campo:
            continue
        novos = set(siglas) - set(campo.get("orgaos") or [])
        if novos:
            campo["orgaos"] = sorted(set(campo.get("orgaos") or []) | set(siglas))
            campo["orgaos_unidade"] = sorted(set(campo.get("orgaos_unidade") or []) | set(siglas))
            campo["vinculo"] = "unidade"
            campo["orgao_manual"] = True
            aplicados += 1
    if aplicados:
        log.info("Órgãos manuais aplicados a %d processos", aplicados)

    if not houve_resposta:
        log.error("Pesquisa Integrada não respondeu em nenhuma consulta.")
    return list(vistos.values())


# =========================================================================== #
# CONSOLIDAÇÃO
# =========================================================================== #

ORDEM_FASE = {"Incluído em pauta": 1, "Edital publicado": 2, "Movimentação no boletim": 3,
              "Despacho do relator": 4, "Julgado": 5}


def consolidar_pesquisa(processos_pesquisa: list[dict]) -> list[dict]:
    """A Pesquisa Integrada já traz tudo por processo: monta a saída direto dela."""
    saida = []
    for p in processos_pesquisa:
        movs = p.get("movimentacoes_pesquisa") or []
        # Dedup por (data, descrição) — a mesma movimentação pode repetir.
        vistas, limpas = set(), []
        for m in movs:
            chave = (m["data"], m["descricao"][:60])
            if chave not in vistas:
                vistas.add(chave)
                limpas.append(m)
        ultima = limpas[0] if limpas else None
        saida.append({
            "numero": p["processo"], "id": so_digitos(p["processo"]),
            "codigo": p.get("codigo"),
            "estado": p.get("estado"),
            "relator": p.get("relator"),
            "assunto": p.get("assunto"),
            "natureza": p.get("natureza"),
            "unidade_tecnica": p.get("unidade_tecnica"),
            "representante_mp": p.get("representante_mp"),
            "unidades": p.get("unidades") or [],
            "interessados": p.get("interessados") or [],
            "orgaos": sorted(p.get("orgaos") or []),
            "orgaos_unidade": p.get("orgaos_unidade") or [],
            "orgaos_interessado": p.get("orgaos_interessado") or [],
            "vinculo": p.get("vinculo"),
            "acordao": p.get("acordao"),
            "movimentacoes": limpas,
            "ultima_movimentacao": ultima,
            "fase_atual": ultima["descricao"][:80] if ultima else None,
            "atualizado_em": ultima["data"] if ultima else None,
            "url_push": p.get("url_push"),
            "garantido": p.get("garantido", False),
        })
    saida.sort(key=lambda p: parse_data(p["atualizado_em"]) or datetime.min.replace(tzinfo=timezone.utc),
               reverse=True)
    return saida


def _consolidar_boletim(movs: list[dict], da_pesquisa: list[dict]) -> list[dict]:
    """Agrupa movimentações por processo e funde com o que veio da pesquisa."""
    proc: dict[str, dict] = {}

    for m in movs:
        p = proc.setdefault(m["processo"], {
            "numero": m["processo"], "id": so_digitos(m["processo"]),
            "movimentacoes": [], "orgaos": set(), "unidades": [],
            "relator": None, "colegiado": None, "assunto": None,
            "natureza": None, "estado": None, "vinculo": None, "abertura": None,
        })
        p["orgaos"].update(m["orgaos"])
        if m["unidades"] and not p["unidades"]:
            p["unidades"] = m["unidades"]
        for campo in ("relator", "colegiado", "natureza"):
            if m.get(campo) and not p[campo]:
                p[campo] = m[campo]
        # Fica o assunto mais completo: o boletim ora traz a ementa inteira,
        # ora só uma linha de relação.
        if m.get("assunto") and len(m["assunto"]) > len(p["assunto"] or ""):
            p["assunto"] = m["assunto"]
        if m["vinculo"] == "unidade jurisdicionada":
            p["vinculo"] = m["vinculo"]
        elif not p["vinculo"]:
            p["vinculo"] = m["vinculo"]
        p["movimentacoes"].append({
            "data": m["data"], "fase": m["fase"],
            "acordao": m.get("acordao"), "colegiado": m.get("colegiado"),
            "relator": m.get("relator"), "edicao": m.get("edicao"),
        })

    for p in da_pesquisa:
        alvo = proc.setdefault(p["processo"], {
            "numero": p["processo"], "id": so_digitos(p["processo"]),
            "movimentacoes": [], "orgaos": set(), "unidades": [],
            "relator": None, "colegiado": None, "assunto": None,
            "natureza": None, "estado": None,
            "vinculo": "unidade jurisdicionada", "abertura": None,
        })
        alvo["orgaos"].update(p.get("orgaos") or [])
        for campo in ("estado", "relator", "assunto", "natureza", "abertura"):
            if p.get(campo):
                alvo[campo] = p[campo]     # a pesquisa é autoritativa
        if p.get("unidades"):
            alvo["unidades"] = p["unidades"]

    saida = []
    for p in proc.values():
        movs_p = sorted(p["movimentacoes"],
                        key=lambda m: (parse_data(m["data"]) or datetime.min.replace(tzinfo=timezone.utc),
                                       ORDEM_FASE.get(m["fase"], 0)))
        # Deduplicar: a mesma fase na mesma data em edições diferentes é repetição.
        vistas, limpas = set(), []
        for m in movs_p:
            chave = (m["data"], m["fase"], m["acordao"])
            if chave not in vistas:
                vistas.add(chave)
                limpas.append(m)
        ultima = limpas[-1] if limpas else None
        saida.append({
            **p,
            "orgaos": sorted(p["orgaos"]),
            "movimentacoes": limpas,
            "ultima_movimentacao": ultima,
            "fase_atual": ultima["fase"] if ultima else None,
            "atualizado_em": ultima["data"] if ultima else None,
        })

    saida.sort(key=lambda p: parse_data(p["atualizado_em"]) or datetime.min.replace(tzinfo=timezone.utc),
               reverse=True)
    return saida


def _dia(iso_str: str | None) -> str | None:
    d = parse_data(iso_str)
    return d.date().isoformat() if d else None


_FUSO_BR = timezone(timedelta(hours=-3))


def _dia_br(iso: str | None):
    """Dia, no horário de Brasília, de um carimbo ISO (None se ilegível)."""
    try:
        d = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(_FUSO_BR).date()


def _baseline_dia_anterior(caminho: str, anterior: dict | None) -> dict | None:
    """Devolve a coleta que serve de base para "novidades".

    Normalmente é o próprio arquivo anterior. Se ele já é de hoje, busca no
    histórico do git a última versão gravada num dia anterior; se não houver
    git ou histórico, fica com o arquivo anterior mesmo.
    """
    import subprocess
    hoje_br = datetime.now(timezone.utc).astimezone(_FUSO_BR).date()
    if not anterior or _dia_br(anterior.get("gerado_em")) != hoje_br:
        return anterior
    try:
        linhas = subprocess.run(
            ["git", "log", "-n", "40", "--format=%H %cI", "--", caminho],
            capture_output=True, text=True, timeout=30, check=True).stdout.split("\n")
        for linha in linhas:
            sha, _, quando = linha.strip().partition(" ")
            dia = _dia_br(quando)
            if not sha or dia is None or dia >= hoje_br:
                continue
            bruto = subprocess.run(["git", "show", f"{sha}:{caminho}"], capture_output=True,
                                   text=True, timeout=60, check=True).stdout
            antigo = json.loads(bruto)
            if isinstance(antigo.get("processos"), list):
                log.info("Novidades: base de comparação = coleta de %s (commit %s)", dia, sha[:7])
                return antigo
    except Exception as e:  # sem git, sem histórico ou arquivo ilegível
        log.warning("Novidades: não foi possível ler a coleta de um dia anterior (%s)", e)
    return anterior


def fica_no_painel(p: dict) -> bool:
    """Aberto, ou acompanhado por escolha (garantido). O resto sai do painel."""
    return normalizar(p.get("estado")) == "aberto" or bool(p.get("garantido"))


_RX_ENCERRADO = re.compile(r"^\s*Processo encerrado", re.I)
_RX_MOTIVO = re.compile(r"Motivo:\s*(.+?)\s*\.?\s*$", re.I | re.S)


def resumir_encerrado(p: dict) -> dict:
    """Registro enxuto de um processo encerrado (sem a lista de movimentações),
    para análise retrospectiva. Não entra no painel."""
    movs = p.get("movimentacoes") or []
    datas = sorted(d for d in (_dia(m.get("data")) for m in movs) if d)
    enc = [m for m in movs if _RX_ENCERRADO.match(m.get("descricao") or "") and _dia(m.get("data"))]
    ult = max(enc, key=lambda m: _dia(m.get("data"))) if enc else None
    motivo = ""
    if ult:
        mm = _RX_MOTIVO.search(ult.get("descricao") or "")
        motivo = mm.group(1).strip() if mm else ""
    return {
        "numero": p.get("numero"), "id": p.get("id"),
        "assunto": p.get("assunto"), "natureza": p.get("natureza"),
        "relator": p.get("relator"), "unidade_tecnica": p.get("unidade_tecnica"),
        "orgaos": p.get("orgaos") or [], "orgaos_unidade": p.get("orgaos_unidade") or [],
        "orgaos_interessado": p.get("orgaos_interessado") or [],
        "vinculo": p.get("vinculo"), "estado": p.get("estado"),
        "acordao": p.get("acordao"), "url_push": p.get("url_push"),
        "data_primeiro_andamento": datas[0] if datas else None,
        "data_ultimo_andamento": datas[-1] if datas else None,
        "data_encerramento": _dia(ult.get("data")) if ult else "",
        "motivo_encerramento": motivo,
        "n_movimentacoes": len(movs),
    }


def montar_encerrados(processos: list[dict], gerado_em: str) -> dict:
    lista = [resumir_encerrado(p) for p in processos if not fica_no_painel(p)]
    # Mais recente primeiro; sem data de encerramento vão para o fim.
    lista.sort(key=lambda r: r["numero"] or "")
    lista.sort(key=lambda r: r["data_encerramento"] or "", reverse=True)
    return {"gerado_em": gerado_em, "total": len(lista), "processos": lista}


def montar(processos: list[dict], ancora: int, avisos: list[str],
           anterior: dict | None = None) -> dict:
    agora = datetime.now(timezone.utc)
    hoje = agora.date()

    # FOCO EM ABERTOS: encerrados saem de todo o painel — EXCETO os que você
    # marcou como acompanhados (garantido=True). Se você os pôs na lista, quer
    # vê-los, abertos ou não; alguns processos de interesse ficam "encerrados"
    # na base mesmo com tramitação recente.
    total_bruto = len(processos)
    encerrados = sum(1 for p in processos if not fica_no_painel(p))
    processos = [p for p in processos if fica_no_painel(p)]

    # --- Novidades desde a coleta anterior --------------------------------
    # "Novo" = processo que não existia no dados.json anterior.
    # "Andamento" = movimentação cuja data é de ontem ou hoje (não estava, ou
    # o processo ganhou movimento recente). Comparar com a coleta anterior é o
    # que permite dizer "entrou no radar ontem" com honestidade.
    numeros_antes: set[str] = set()
    movs_antes: dict[str, set] = {}
    if anterior and isinstance(anterior.get("processos"), list):
        for p in anterior["processos"]:
            numeros_antes.add(p.get("numero"))
            movs_antes[p.get("numero")] = {
                (m.get("data"), (m.get("descricao") or "")[:60])
                for m in (p.get("movimentacoes") or [])
            }

    # Andamentos: o que é NOVO em relação à coleta anterior. Duas fontes de
    # verdade, combinadas para robustez:
    #  - comparação com a coleta anterior (o que não estava lá é novo), que
    #    resiste a falhas: se a coleta pulou um dia, o movimento de dois dias
    #    atrás ainda aparece por não ter sido visto antes;
    #  - janela de data (últimos 3 dias) como teto, para a primeira coleta com
    #    baseline não despejar meses de histórico de uma vez.
    limite_and = (hoje - timedelta(days=3)).isoformat()
    novos_processos = []
    andamentos_novos = []
    for p in processos:
        eh_novo = numeros_antes and p["numero"] not in numeros_antes
        if eh_novo:
            novos_processos.append({
                "processo": p["numero"], "orgaos": p["orgaos"],
                "assunto": p["assunto"], "natureza": p.get("natureza"),
                "relator": p.get("relator"), "estado": p.get("estado"),
            })
        conhecidas = movs_antes.get(p["numero"], set())
        for m in (p.get("movimentacoes") or []):
            dia = _dia(m.get("data"))
            if not dia or dia < limite_and:
                continue
            chave = (m.get("data"), (m.get("descricao") or "")[:60])
            # O critério principal é "não estava na coleta anterior". A janela de
            # data só evita o despejo inicial. Sem baseline, nada é novo ainda.
            if not numeros_antes:
                continue
            if chave in conhecidas:
                continue
            andamentos_novos.append({
                "processo": p["numero"], "orgaos": p["orgaos"],
                "assunto": p["assunto"], "data": m.get("data"),
                "descricao": m.get("descricao"), "acordao": m.get("acordao"),
                "novo_no_radar": eh_novo,
            })
    andamentos_novos.sort(key=lambda a: a["data"] or "", reverse=True)

    por_orgao = []
    for sigla, cfg in UNIDADES.items():
        do_orgao = [p for p in processos if sigla in p["orgaos"]]
        if do_orgao:
            como_unidade = sum(1 for p in do_orgao if sigla in (p.get("orgaos_unidade") or []))
            por_orgao.append({"orgao": sigla, "nome": cfg["nome"], "total": len(do_orgao),
                              "como_unidade": como_unidade,
                              "como_interessado": len(do_orgao) - como_unidade})

    # Quantos processos entram por unidade jurisdicionada vs só como interessado.
    so_interesse = sum(1 for p in processos if p.get("vinculo") == "interessado")

    # Distribuição por tipo (todos já são abertos).
    tipos: dict[str, int] = {}
    for p in processos:
        t = (p.get("natureza") or "Não classificado").strip()
        tipos[t] = tipos.get(t, 0) + 1
    por_tipo = sorted(({"tipo": k, "total": v, "abertos": v} for k, v in tipos.items()),
                      key=lambda x: -x["total"])

    # Distribuição por relator — terceiro gráfico do topo.
    relatores: dict[str, int] = {}
    for p in processos:
        r = (p.get("relator") or "Não distribuído").strip()
        relatores[r] = relatores.get(r, 0) + 1
    por_relator = sorted(({"relator": k, "total": v} for k, v in relatores.items()),
                         key=lambda x: -x["total"])

    # Distribuição por Unidade Responsável por Agir (unidade técnica do TCU) e por
    # Representante do MP junto ao TCU. Só entram no gráfico os processos que têm
    # o campo preenchido — se a API não expõe, os agregados vêm vazios e o painel
    # oculta os gráficos correspondentes.
    unidades_resp: dict[str, int] = {}
    for p in processos:
        u = (p.get("unidade_tecnica") or "").strip()
        if u:
            unidades_resp[u] = unidades_resp.get(u, 0) + 1
    por_unidade_resp = sorted(({"unidade": k, "total": v} for k, v in unidades_resp.items()),
                              key=lambda x: -x["total"])

    representantes: dict[str, int] = {}
    for p in processos:
        r = (p.get("representante_mp") or "").strip()
        if r:
            representantes[r] = representantes.get(r, 0) + 1
    por_representante = sorted(({"representante": k, "total": v} for k, v in representantes.items()),
                              key=lambda x: -x["total"])

    movs = [{**m, "processo": p["numero"], "assunto": p["assunto"],
             "natureza": p.get("natureza"), "orgaos": p["orgaos"], "estado": p["estado"]}
            for p in processos for m in p["movimentacoes"]]
    movs.sort(key=lambda m: parse_data(m["data"]) or datetime.min.replace(tzinfo=timezone.utc),
              reverse=True)

    # Ranking do último mês: processos com mais movimentações nos últimos 30
    # dias. Vira gráfico de barras clicável no painel.
    limite_30 = (hoje - timedelta(days=30)).isoformat()
    contagem_mes: dict[str, dict] = {}
    for p in processos:
        recentes_p = [m for m in p["movimentacoes"] if (_dia(m["data"]) or "") >= limite_30]
        if recentes_p:
            contagem_mes[p["numero"]] = {
                "processo": p["numero"], "orgaos": p["orgaos"],
                "assunto": p["assunto"], "relator": p.get("relator"),
                "movimentacoes_mes": len(recentes_p),
            }
    ranking_mes = sorted(contagem_mes.values(), key=lambda x: -x["movimentacoes_mes"])[:8]

    # Movimentações da última semana — SÓ inclusão em pauta ou acórdão publicado.
    # O feed deixa de listar despachos internos e passa a marcar apenas os
    # eventos de peso: entrou em pauta (vai a julgamento) ou saiu acórdão.
    def evento_relevante(m: dict) -> str | None:
        if m.get("acordao"):
            return "acordao"
        desc = normalizar(m.get("descricao") or m.get("fase"))
        # "incluído em pauta", "incluida em pauta", "inclusão em pauta"
        if "pauta" in desc and ("inclu" in desc or "pautad" in desc):
            return "pauta"
        return None

    limite_feed = (hoje - timedelta(days=30)).isoformat()
    recentes = []
    for m in movs:
        if (_dia(m["data"]) or "") < limite_feed:
            continue
        tipo_ev = evento_relevante(m)
        if tipo_ev:
            recentes.append({**m, "evento": tipo_ev})

    return {
        "versao": 2,
        "gerado_em": agora.isoformat(),
        "gerado_em_br": agora.astimezone().strftime("%d/%m/%Y às %H:%M"),
        "ancora_btcu": ancora,
        "tem_estado": any(p["estado"] for p in processos),
        "avisos": avisos,
        "totais": {
            "processos": len(processos),
            "movimentacoes": len(movs),
            "abertos": len(processos),
            "encerrados_ocultos": encerrados,
            "so_interesse": so_interesse,
        },
        "garantidos": [p["numero"] for p in processos if p.get("garantido")],
        "novos_processos": novos_processos,
        "andamentos_novos": andamentos_novos[:40],
        "tem_baseline": bool(numeros_antes),
        "por_orgao": por_orgao,
        "por_tipo": por_tipo,
        "por_relator": por_relator,
        "por_unidade_resp": por_unidade_resp,
        "por_representante": por_representante,
        "ranking_mes": ranking_mes,
        "processos": processos,
        "movimentacoes_recentes": recentes[:60],
        "movimentacoes": movs[:200],
    }


def salvar(payload: dict, caminho: str) -> None:
    destino = os.path.abspath(caminho)
    pasta = os.path.dirname(destino) or "."
    os.makedirs(pasta, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=pasta, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, destino)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


# =========================================================================== #


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Processos do TCU com o MPO como unidade jurisdicionada.")
    ap.add_argument("--saida", default="site/dados.json")
    ap.add_argument("--com-boletim", action="store_true",
                    help="além da Pesquisa Integrada, varre o boletim para captar pauta futura")
    ap.add_argument("--desde-id", type=int, default=None,
                    help="com --com-boletim: id inicial do boletim (22110≈ago/2024)")
    ap.add_argument("--max-edicoes", type=int, default=60)
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")

    http = sessao_http()
    avisos: list[str] = []

    # Fonte primária: Pesquisa Integrada. Traz a lista COMPLETA de processos do
    # MPO, com estado, relator, assunto, movimentações e acórdãos.
    garantidos, orgaos_manuais = carregar_garantidos()
    da_pesquisa = consultar_pesquisa(http, garantidos, orgaos_manuais)
    if not da_pesquisa:
        avisos.append("A Pesquisa Integrada do TCU não respondeu nesta execução. "
                      "Tente novamente mais tarde; o site pode estar instável.")
        if os.path.exists(args.saida):
            log.warning("Nada coletado; %s anterior preservado.", args.saida)
            return 0
        log.error("Nada coletado e não há arquivo anterior.")
        return 1

    processos = consolidar_pesquisa(da_pesquisa)

    # Camada opcional: o boletim adiciona pauta futura (a Pesquisa não distingue
    # "vai ser julgado" de "foi julgado"). Só quando pedido, para não pesar.
    ancora = args.desde_id or BTCU_ANCORA
    if args.com_boletim:
        if not args.desde_id:
            try:
                with open(args.saida, encoding="utf-8") as f:
                    ancora = max(ancora, int(json.load(f).get("ancora_btcu", ancora)))
            except (OSError, ValueError, TypeError):
                pass
        movs, ancora = varrer_btcu(http, ancora, args.max_edicoes)
        emedados = {p["numero"] for p in processos}
        extras = [m for m in movs if m["processo"] not in emedados]
        if extras:
            processos += _consolidar_boletim(extras, [])
            log.info("Boletim: %d processos adicionais não vistos na Pesquisa", len(extras))

    # Carrega a coleta anterior ANTES de sobrescrever, para detectar o que é novo
    # desde ontem. Sem baseline (primeira execução), nada é marcado como novo.
    anterior = None
    try:
        with open(args.saida, encoding="utf-8") as f:
            anterior = json.load(f)
    except (OSError, ValueError, TypeError):
        anterior = None
    # Se o painel já coletou hoje (cada mudança publicada dispara uma coleta), a
    # comparação com a coleta de minutos atrás esvaziaria a caixa de novidades.
    # Nesse caso a base de comparação é a última coleta de um dia anterior.
    anterior = _baseline_dia_anterior(args.saida, anterior)

    payload = montar(processos, ancora, avisos, anterior)
    salvar(payload, args.saida)
    log.info("%s gravado: %d processos, %d movimentações.",
             args.saida, len(processos), sum(len(p["movimentacoes"]) for p in processos))
    # Encerrados que a coleta recebeu e o painel não mostra: guardados à parte
    # (site/encerrados.json, não linkado) para análise retrospectiva do ano.
    # Só é gravado quando a Pesquisa respondeu; o retorno antecipado acima
    # preserva o arquivo anterior.
    caminho_enc = os.path.join(os.path.dirname(args.saida) or ".", "encerrados.json")
    enc = montar_encerrados(processos, payload["gerado_em"])
    salvar(enc, caminho_enc)
    log.info("%s gravado: %d encerrados (totais.encerrados_ocultos = %d).",
             caminho_enc, enc["total"], payload["totais"]["encerrados_ocultos"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
