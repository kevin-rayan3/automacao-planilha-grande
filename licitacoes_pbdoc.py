"""
Situação no PBdoc dos processos de compra em tramitação (SIGCS, docs/17 da pasta central).

Para cada processo da lista (sigcs.licitacao_item, importada da planilha "Consolidado geral" com
Arrematante em branco), abre o processo no PBdoc e lê:
  - setor atual (sigla e nome), situação ("Aguardando Andamento", "Caixa de Entrada"...), assunto e
    expedientes pendentes;
  - o histórico completo (página "exibirAntigo"): datas, trâmites, documentos anexados e anotações;
  - o texto do último despacho juntado.
Com isso deduz a fase (abertura → ... → contrato/ata → arquivado) pelos títulos dos anexos e grava
uma linha por processo em sigcs.licitacao_processo. Nome e matrícula de servidor não são guardados.

Roda como passo próprio do workflow do PBDOC (main.yml), com o usuário de banco robo_licitacoes
(Secret SIGCS_DB_URL_LICITACOES): uma falha aqui não afeta as NFs, e vice-versa.
O repositório é público: o log mostra só totais, nunca nº de processo, setor ou texto.

Variáveis: PBDOC_USER, PBDOC_PASS, PBDOC_PROXY (opcional), SIGCS_DB_URL.
Execução local de teste: sem PBDOC_USER/PBDOC_PASS, pede no terminal (a senha não aparece).
"""
import json
import os
import re
import sys
import time
from datetime import date, datetime

import pytz

from scraper_pbdoc import (FALHAS_NAVEGADOR, LoginRecusado, PBdocIndisponivel, SessaoPBdoc,
                           abrir_sessao, fazer_login, resumo)
from sigcs_banco import Banco

BASE = "https://pbdoc.pb.gov.br/sigaex/app/expediente/doc/"
URL_PROCESSO = BASE + "exibir?sigla={}"
URL_HISTORICO = BASE + "exibirAntigo?sigla={}"
PAUSA_HISTORICO = 2.5          # o histórico só abre depois da página do processo (sem a pausa: erro 500)
PAUSA_ENTRE_PROCESSOS = 1
MAX_FALHAS_SEGUIDAS = 3
FUSO = pytz.timezone("America/Fortaleza")

# ── Leitura das páginas (JavaScript no próprio Chrome, o mesmo testado no estudo de 02/12) ──
JS_PROCESSO = r"""
const a = document.querySelector('a[href^="/siga/app/lotacao/exibir"]');
const corpo = document.body.innerText.replace(/[ \t]+/g, ' ');
const situ = (corpo.match(/(?:Volume|Volume Único|Processo)[^\[\n]{0,5}-\s*([^\[\n]+?)\s*\[/) || [])[1] || null;
const assunto = (corpo.replace(/\s+/g, ' ').match(/ASSUNTO\s+(.{3,300}?)\s+Tipo Documental/) || [])[1] || null;
const pend = corpo.match(/Expedientes não juntados:([\s\S]*?)(?:Volumes|Documentos Relacionados|$)/);
const titulo = a ? (a.getAttribute('title') || (a.querySelector('[title]') || {getAttribute: () => ''}).getAttribute('title') || '') : '';
return JSON.stringify({
  login: location.href.includes('/login'),
  setor: a ? a.textContent.trim() : null,
  setor_nome: titulo || null,
  situacao: situ,
  assunto: assunto,
  pendencias: pend ? (pend[1].match(/[A-Z]{3}-[A-Z]{3}-\d{4}\/\d+/g) || []).length : 0,
});
"""

JS_HISTORICO = r"""
const ev = []; let data = '';
document.querySelectorAll('table tr').forEach(tr => {
  const td = [...tr.querySelectorAll('td')].map(t => t.textContent.replace(/\s+/g, ' ').trim());
  if (td.length < 7) return;
  let c = td;
  if (/^\d{2}\/\d{2}\/\d{2}$/.test(c[0])) { data = c[0]; c = c.slice(1); } else if (c[0] === '') { c = c.slice(1); }
  ev.push({data: data, evento: c[0], de: c[1], para: c[3], desc: c[5] || ''});
});
return JSON.stringify({login: location.href.includes('/login'), erro: document.title.includes('Erro'), eventos: ev});
"""

JS_DESPACHO = r"""
const t = document.body.innerText.replace(/[ \t]+/g, ' ');
return JSON.stringify({login: location.href.includes('/login'), texto: t});
"""

# ── Fase pelos títulos dos documentos anexados (docs/17 §11.2; PROVÁVEL, ajustar com o uso) ──
FASES = [
    (8, "Contrato/ata assinado", re.compile(r"CONTRATO\s*N[º°O]?\s*\.?\s*\d|CONTRATO\s*-?\s*\d{3,4}\s*-\s*20\d\d|EXTRATO DO CONTRATO"
                                             r"|RECIBO PNCP[^|]*CONTRATO|ATA DE REGISTRO DE PRE[ÇC]OS\s*N", re.I)),
    (7, "Homologado", re.compile(r"HOMOLOGA", re.I)),
    (6, "Sessão/julgamento", re.compile(r"ATA D[AE] SESS|JULGAMENTO|ADJUDICA|RESULTADO D[OA] (?:JULGAMENTO|SESS|LICITA|SELE|PREG)"
                                        r"|RECURSO|IMPUGNA", re.I)),
    # Minuta e parecer sobre o edital não são o edital publicado (05367: "MINUTA DE EDITAL", "PARECER ... ANÁLISE DE EDITAL").
    (5, "Edital publicado", re.compile(r"^(?!.*(?:MINUTA|PARECER)).*(?:EDITAL|AVISO DE)", re.I)),
    (4, "Jurídico", re.compile(r"PARECER JUR", re.I)),
    (3, "Pesquisa de preços", re.compile(r"PESQUISA DE PRE|COTA[ÇC]|CESTA DE PRE|MAPA COMPARATIVO|MAPA DE COTA", re.I)),
    (2, "Planejamento (TR/DFD)", re.compile(r"TERMO DE REFER|\bT\.?R\b|_T\.R|\bDFD\b|DOCUMENTO DE FORMALIZA", re.I)),
]
FASE_ARQUIVADO = (9, "Arquivado")
FASE_INICIO = (1, "Abertura")
EVENTOS_RELEVANTES = re.compile(r"^(Recebimento|Trâmite|Juntada|Anexação|Anotação|Criação|Apensação|Arquiv|Desarquiv|"
                                r"Sobrest|Desobrest|Cancel)")


def data_curta(s):
    m = re.match(r"(\d{2})/(\d{2})/(\d{2})$", s or "")
    return date(2000 + int(m.group(3)), int(m.group(2)), int(m.group(1))) if m else None


def titulo_anexo(desc):
    return re.sub(r"\s*Assinado por:.*$", "", desc or "").replace("| Assinar", "").strip()


def analisar(pagina, historico):
    """Junta o que foi lido nas duas páginas. Devolve o dicionário da linha de sigcs.licitacao_processo."""
    eventos = [e for e in historico["eventos"] if e.get("data") and EVENTOS_RELEVANTES.match(e.get("evento", ""))]
    eventos.reverse()   # a página lista do mais novo para o mais antigo, volume por volume
    for e in eventos:
        e["dia"] = data_curta(e["data"])
    eventos = [e for e in eventos if e["dia"]]
    eventos.sort(key=lambda e: e["dia"])      # estável: mantém a ordem da página no mesmo dia
    if not eventos:
        raise ValueError("histórico sem eventos")

    anexos = [(e["dia"], titulo_anexo(e["desc"])) for e in eventos if e["evento"] == "Anexação"]
    # Data da ÚLTIMA vez de cada marco: processo com 2ª sessão repete TR, pesquisa e edital, e o que
    # interessa é o ciclo atual (05367: 1ª sessão em julho, 2ª em setembro).
    marcos = {}
    for dia, titulo in anexos:
        for num, nome, regra in FASES:
            if regra.search(titulo):
                marcos[nome] = (num, dia)
    arquivado = any(e["evento"].startswith("Arquiv") for e in eventos) and "ARQUIVO" in (pagina.get("situacao") or "").upper()
    if arquivado:
        dia_arq = max(e["dia"] for e in eventos if e["evento"].startswith("Arquiv"))
        marcos[FASE_ARQUIVADO[1]] = (FASE_ARQUIVADO[0], dia_arq)
    fase = max(marcos.values(), key=lambda x: x[0])[0] if marcos else FASE_INICIO[0]
    nome_fase = next((n for n, (num, _) in marcos.items() if num == fase), FASE_INICIO[1])

    anotacoes = [e for e in eventos if e["evento"] == "Anotação" and e["desc"]]
    despachos = [e for e in eventos if e["evento"] == "Juntada" and re.search(r"PBS-DES-\d{4}/\d+", e["desc"])]
    return {
        "assunto": pagina.get("assunto"),
        "aberto_em": eventos[0]["dia"],
        "setor": pagina.get("setor"),
        "setor_nome": pagina.get("setor_nome"),
        "situacao": pagina.get("situacao"),
        "ultima_movimentacao": eventos[-1]["dia"],
        "fase": fase,
        "fase_nome": nome_fase,
        "marcos": [{"marco": n, "data": d.isoformat()} for n, (_, d) in sorted(marcos.items(), key=lambda x: (x[1][1], x[1][0]))],
        "ultima_anotacao": anotacoes[-1]["desc"][:600] if anotacoes else None,
        "ultima_anotacao_data": anotacoes[-1]["dia"] if anotacoes else None,
        "despacho": re.search(r"PBS-DES-\d{4}/\d+", despachos[-1]["desc"]).group(0) if despachos else None,
        "ultimo_despacho_data": despachos[-1]["dia"] if despachos else None,
        "pendencias": pagina.get("pendencias") or 0,
        "eventos": len(eventos),
    }


def texto_despacho(texto):
    """Corpo do despacho: depois da linha "Assunto:" e antes da data/assinatura ("João Pessoa, ...")."""
    t = re.sub(r"[ \t]+", " ", texto or "")
    m = re.search(r"DESPACHO\s+N[º°]?[^\n]*\n(?:.*\n)*?\s*Assunto:[^\n]*\n([\s\S]*?)\n\s*(?:João Pessoa|Jo[aã]o Pessoa|Campina Grande)\s*,", t)
    corpo = m.group(1) if m else ""
    if not corpo:
        i = t.find("DESPACHO")
        corpo = t[i:i + 700] if i >= 0 else ""
    corpo = " ".join(corpo.split())
    return corpo[:700] or None


class Leitor:
    def __init__(self, sessao):
        self.s = sessao

    def _abrir(self, url, js):
        """Abre a página e roda o JavaScript; refaz o login uma vez se a sessão caiu."""
        for tentativa in (1, 2):
            self.s.driver.get(url)
            r = json.loads(self.s.driver.execute_script(js))
            if not r.get("login"):
                return r
            if tentativa == 1:
                print("[AVISO] A sessão do PBdoc expirou. Fazendo login novamente...")
                fazer_login(self.s.driver, self.s.username, self.s.password)
        raise PBdocIndisponivel("A sessão do PBdoc caiu e o novo login não resolveu.")

    def ler(self, numero):
        pagina = self._abrir(URL_PROCESSO.format(numero), JS_PROCESSO)
        if not pagina.get("setor"):
            raise ValueError("página do processo sem setor (processo inexistente ou sem acesso)")
        time.sleep(PAUSA_HISTORICO)
        historico = self._abrir(URL_HISTORICO.format(numero), JS_HISTORICO)
        if historico.get("erro") or not historico.get("eventos"):
            time.sleep(PAUSA_HISTORICO * 2)       # segunda chance: o PBdoc às vezes demora a preparar o histórico
            self._abrir(URL_PROCESSO.format(numero), JS_PROCESSO)
            time.sleep(PAUSA_HISTORICO * 2)
            historico = self._abrir(URL_HISTORICO.format(numero), JS_HISTORICO)
            if historico.get("erro") or not historico.get("eventos"):
                raise ValueError("histórico não abriu")
        linha = analisar(pagina, historico)
        linha["ultimo_despacho"] = None
        if linha.pop("despacho"):
            try:
                desp = self._abrir(URL_PROCESSO.format(despachos_sigla(historico)), JS_DESPACHO)
                linha["ultimo_despacho"] = texto_despacho(desp.get("texto"))
            except (ValueError, json.JSONDecodeError):
                pass
        return linha


def despachos_sigla(historico):
    siglas = [re.search(r"PBS-DES-\d{4}/\d+", e.get("desc", "")).group(0) for e in historico["eventos"]
              if e.get("evento") == "Juntada" and re.search(r"PBS-DES-\d{4}/\d+", e.get("desc", ""))]
    return siglas[0]    # a página lista do mais novo para o mais antigo: o primeiro é o último juntado


COLUNAS = ["assunto", "aberto_em", "setor", "setor_nome", "situacao", "ultima_movimentacao", "fase", "fase_nome", "marcos",
           "ultimo_despacho", "ultimo_despacho_data", "ultima_anotacao", "ultima_anotacao_data", "pendencias", "eventos"]


def gravar(banco, lidos, falhas):
    """lidos: {numero: linha}; falhas: {numero: motivo}. Uma transação para tudo."""
    agora = datetime.now(FUSO)

    def fn(con, execucao):
        with con.cursor() as cur:
            for numero, l in lidos.items():
                valores = [json.dumps(l[c], ensure_ascii=False) if c == "marcos" else l[c] for c in COLUNAS]
                cur.execute(
                    f"insert into sigcs.licitacao_processo (numero, {', '.join(COLUNAS)}, lido_em, erro, erro_em) "
                    f"values (%s, {', '.join(['%s'] * len(COLUNAS))}, %s, null, null) "
                    f"on conflict (numero) do update set {', '.join(f'{c} = excluded.{c}' for c in COLUNAS)}, "
                    f"lido_em = excluded.lido_em, erro = null, erro_em = null",
                    [numero, *valores, agora])
            for numero, motivo in falhas.items():
                cur.execute("insert into sigcs.licitacao_processo (numero, erro, erro_em) values (%s, %s, %s) "
                            "on conflict (numero) do update set erro = excluded.erro, erro_em = excluded.erro_em",
                            [numero, motivo[:300], agora])
        return f"{len(lidos)} processos lidos, {len(falhas)} com falha"
    return banco.gravar(fn)


def lista_processos(banco):
    with banco._conectar() as con:
        return [r[0] for r in con.execute("select distinct processo from sigcs.licitacao_item order by 1").fetchall()]


def main():
    print("--- Situação dos processos de compra no PBdoc ---")
    banco = Banco(publico=True)
    if not banco.ativo:
        print("[ERRO CRÍTICO] SIGCS_DB_URL não configurada: este robô lê a lista e grava só no banco.")
        return False
    banco.iniciar()

    username, password = os.environ.get("PBDOC_USER"), os.environ.get("PBDOC_PASS")
    if (not username or not password) and sys.stdin.isatty():
        import getpass
        username = input("Usuário do PBdoc: ")
        password = getpass.getpass("Senha do PBdoc (não aparece): ")
    if not username or not password:
        print("[ERRO CRÍTICO] Credenciais do PBdoc não encontradas nos Secrets.")
        banco.finalizar(False, mensagem="credenciais do PBdoc ausentes")
        return False

    try:
        processos = lista_processos(banco)
    except Exception as e:
        print(f"[ERRO CRÍTICO] Não foi possível ler a lista de processos ({type(e).__name__}).")
        banco.finalizar(False, mensagem="lista de processos não lida")
        return False
    print(f"[INFO] {len(processos)} processos na lista.")
    if not processos:
        banco.gravado = True
        banco.finalizar(True, linhas=0, mensagem="lista vazia")
        return True

    try:
        sessao = SessaoPBdoc(username, password)
    except (LoginRecusado, PBdocIndisponivel) as e:
        print(f"[ERRO CRÍTICO] {e}")
        banco.finalizar(False, mensagem=str(e)[:300])
        return False
    print("[SUCESSO] Login realizado.")

    leitor = Leitor(sessao)
    lidos, falhas = {}, {}
    seguidas = 0
    concluido = False
    try:
        for i, numero in enumerate(processos, start=1):
            try:
                lidos[numero] = leitor.ler(numero)
                seguidas = 0
            except (ValueError, json.JSONDecodeError) as e:
                falhas[numero] = f"{type(e).__name__}: {e}"
            except FALHAS_NAVEGADOR as e:
                falhas[numero] = resumo(e)
                seguidas += 1
                print(f"[AVISO] O navegador falhou num processo ({type(e).__name__}).")
                if seguidas >= MAX_FALHAS_SEGUIDAS:
                    raise PBdocIndisponivel(f"{seguidas} processos seguidos não abriram no PBdoc.")
                sessao.fechar()
                sessao.driver = abrir_sessao(username, password)
            if i % 10 == 0:
                print(f"[INFO] {i} de {len(processos)} processos...")
            time.sleep(PAUSA_ENTRE_PROCESSOS)
        concluido = True
    except (LoginRecusado, PBdocIndisponivel) as e:
        print(f"[ERRO CRÍTICO] {e} O que já foi lido será gravado.")
    finally:
        sessao.fechar()

    gravado = gravar(banco, lidos, falhas) if (lidos or falhas) else None
    fases = {}
    for l in lidos.values():
        fases[l["fase_nome"]] = fases.get(l["fase_nome"], 0) + 1
    resumo_txt = (f"{len(lidos)} de {len(processos)} processos lidos, {len(falhas)} com falha; fases: "
                  + ", ".join(f"{k} {v}" for k, v in sorted(fases.items())))
    print(f"[INFO] {resumo_txt}")
    ok = banco.finalizar(concluido and gravado is not None, linhas=len(lidos), mensagem=resumo_txt)
    # Falha em poucos processos (ex.: um processo sem acesso) não marca a execução como erro; em metade ou mais, marca.
    return ok and len(falhas) < len(processos) / 2


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
