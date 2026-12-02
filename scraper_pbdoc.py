import sys
import time
import gspread
import os
import pytz
import requests
import urllib3
import google.auth.exceptions
from datetime import datetime
from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

# --- 1. CONFIGURAÇÃO ---
LOGIN_URL = "https://pbdoc.pb.gov.br/siga/public/app/login"
PROCESSO_URL = "https://pbdoc.pb.gov.br/sigaex/app/expediente/doc/exibir?sigla={}"
# Endereço da planilha no Secret PBDOC_SHEET_URL: o repositório é público e a planilha abre por link.
GOOGLE_SHEET_URL = os.environ.get('PBDOC_SHEET_URL', '').strip()
CREDENTIALS_FILE = 'credentials.json'
SELETOR_SETOR = 'a[href^="/siga/app/lotacao/exibir"] span'
SETOR_NAO_ENCONTRADO = "Setor não encontrado na página"
FUSO_HORARIO_LOCAL = pytz.timezone('America/Fortaleza')
TAMANHO_LOTE = 50

# --- SAÍDA PELO BRASIL ---
# O PBdoc só aceita conexões do Brasil. No GitHub Actions o Chrome sai por um túnel SSH até
# um servidor em São Paulo (ex.: socks5://127.0.0.1:1080). Sem a variável, conexão direta.
PROXY_PBDOC = os.environ.get('PBDOC_PROXY', '').strip()

# --- DEFINIÇÃO DOS CABEÇALHOS DAS COLUNAS ---
COL_PROCESSO_HEADER = "N° DO PBDOC DA SOLICITAÇÃO DE PAGAMENTO"
COL_SETOR_HEADER = "LOCALIZAÇÃO"
COL_TIMESTAMP_HEADER = "ATUALIZADO EM"
COL_PULAR_HEADER = "PAGO?"
PALAVRA_PARA_PULAR = "Sim"

# --- NOVAS TENTATIVAS EM FALHAS PASSAGEIRAS ---
# Sem limite próprio, o Selenium só desiste de uma página aos 120 s, com um erro que derruba tudo.
TEMPO_CARREGAR_PAGINA = 60
TENTATIVAS_LOGIN = 3
ESPERA_ENTRE_LOGINS = 60
# Processos seguidos que não abrem mesmo com um Chrome novo: o PBdoc está fora do ar.
MAX_FALHAS_SEGUIDAS = 3
# Erros passageiros do Google Sheets (503, conexão caída): espera 15, 30, 60 e 120 s.
TENTATIVAS_PLANILHA = 5
CODIGOS_PASSAGEIROS = {429, 500, 502, 503, 504}

FALHAS_NAVEGADOR = (WebDriverException, urllib3.exceptions.HTTPError, OSError)
FALHAS_PLANILHA = (gspread.exceptions.APIError, requests.exceptions.RequestException,
                   google.auth.exceptions.TransportError)


class LoginRecusado(Exception):
    """O PBdoc respondeu, mas não passou da tela de login: tentar de novo não resolve."""


class PBdocIndisponivel(Exception):
    """O PBdoc não respondeu nem depois das novas tentativas."""


def resumo(erro):
    linhas = str(erro).strip().splitlines()
    return f"{type(erro).__name__}: {linhas[0][:200] if linhas else ''}"


def na_planilha(descricao, funcao, *args):
    """Chama o Google Sheets e tenta de novo em erro passageiro."""
    for tentativa in range(1, TENTATIVAS_PLANILHA + 1):
        try:
            return funcao(*args)
        except FALHAS_PLANILHA as e:
            codigo = getattr(getattr(e, 'response', None), 'status_code', None)
            if isinstance(e, gspread.exceptions.APIError) and codigo not in CODIGOS_PASSAGEIROS:
                raise
            if tentativa == TENTATIVAS_PLANILHA:
                raise
            espera = 15 * 2 ** (tentativa - 1)
            print(f"[AVISO] O Google Sheets falhou ao {descricao} ({resumo(e)}). Nova tentativa em {espera} s...")
            time.sleep(espera)


def enviar_lote(worksheet, updates_a_fazer):
    print(f"\n[INFO] Enviando lote de {len(updates_a_fazer)} atualizações para a planilha...")
    na_planilha("gravar o lote", worksheet.batch_update, updates_a_fazer)
    print("[SUCESSO] Lote enviado.")


# --- BANCO DO SIGCS (Fase 4 da migração: gravação dupla) ---
# Além das colunas Localização e Atualizado em, o setor de cada processo vai para o banco de onde
# o site lê, ligado ao nº do processo (e não à linha da planilha): processo_tramite guarda cada
# leitura (histórico) e processo_pagamento, o setor atual. Gravado em lotes, durante a execução.
LOTE_BANCO = 200


def gravar_banco(banco, leituras):
    """Grava [(processo, setor, lido_em)] no banco. Devolve True se gravou (ou não havia o que gravar)."""
    if not leituras or not banco.ativo:
        return True

    def gravar(con, execucao):
        with con.cursor() as cur:
            cur.executemany("insert into sigcs.processo_tramite (numero, lido_em, setor, execucao_id)"
                            " values (%s, %s, %s, %s) on conflict do nothing",
                            [(n, quando, setor, execucao) for n, setor, quando in leituras])
            cur.executemany("insert into sigcs.processo_pagamento (numero, setor, atualizado_em) values (%s, %s, %s)"
                            " on conflict (numero) do update set setor = excluded.setor, atualizado_em = excluded.atualizado_em"
                            " where excluded.atualizado_em >= coalesce(sigcs.processo_pagamento.atualizado_em, '-infinity')",
                            [(n, setor, quando) for n, setor, quando in leituras])
        return f"{len(leituras)} processos"
    return banco.gravar(gravar) is not None


def novo_navegador():
    chrome_options = webdriver.ChromeOptions()
    chrome_options.add_argument("--headless")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    if PROXY_PBDOC:
        chrome_options.add_argument(f"--proxy-server={PROXY_PBDOC}")
    driver = webdriver.Chrome(options=chrome_options)
    driver.set_page_load_timeout(TEMPO_CARREGAR_PAGINA)
    return driver


def fechar_navegador(driver):
    if driver is None:
        return
    try:
        driver.quit()
    except Exception:
        pass


def fazer_login(driver, username, password):
    driver.get(LOGIN_URL)
    WebDriverWait(driver, 10).until(EC.presence_of_element_located((By.NAME, "username"))).send_keys(username)
    driver.find_element(By.NAME, "password").send_keys(password)
    driver.find_element(By.CSS_SELECTOR, "button[type='submit']").click()
    try:
        WebDriverWait(driver, 15).until(EC.url_contains("mesa"))
    except TimeoutException:
        # Página carregada e ainda no login: usuário ou senha recusados. Não insiste,
        # para não arriscar bloquear a conta no PBdoc.
        if "login" in driver.current_url and driver.execute_script("return document.readyState") == "complete":
            raise LoginRecusado("O PBdoc não passou da tela de login. Confira os Secrets PBDOC_USER e PBDOC_PASS.")
        raise


def abrir_sessao(username, password):
    """Abre o Chrome e entra no PBdoc. Cada tentativa usa um Chrome novo."""
    for tentativa in range(1, TENTATIVAS_LOGIN + 1):
        driver = None
        try:
            driver = novo_navegador()
            fazer_login(driver, username, password)
            return driver
        except LoginRecusado:
            fechar_navegador(driver)
            raise
        except FALHAS_NAVEGADOR as e:
            fechar_navegador(driver)
            print(f"[AVISO] O login no PBdoc falhou (tentativa {tentativa} de {TENTATIVAS_LOGIN}): {resumo(e)}")
            if tentativa < TENTATIVAS_LOGIN:
                time.sleep(ESPERA_ENTRE_LOGINS)
    raise PBdocIndisponivel(f"O PBdoc não respondeu ao login em {TENTATIVAS_LOGIN} tentativas.")


def ler_setor(driver, processo):
    """Abre o processo no PBdoc e devolve o setor, ou None se a página não mostrar o setor."""
    driver.get(PROCESSO_URL.format(processo))
    try:
        elemento_setor = WebDriverWait(driver, 10).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, SELETOR_SETOR))
        )
        return elemento_setor.text.strip()
    except TimeoutException:
        return None


class SessaoPBdoc:
    """Chrome logado no PBdoc. Troca o Chrome por um novo quando ele trava."""

    def __init__(self, username, password):
        self.username = username
        self.password = password
        self.driver = abrir_sessao(username, password)

    def fechar(self):
        fechar_navegador(self.driver)
        self.driver = None

    def buscar_setor(self, processo):
        """Devolve o setor ou SETOR_NAO_ENCONTRADO. Devolve None se o processo não abriu."""
        for tentativa in (1, 2):
            try:
                setor = ler_setor(self.driver, processo)
                if setor is None and "login" in self.driver.current_url:
                    # A sessão caiu: entra de novo e tenta mais uma vez, em vez de gravar
                    # "não encontrado" no resto da planilha.
                    print("[AVISO] A sessão do PBdoc expirou. Fazendo login novamente...")
                    fazer_login(self.driver, self.username, self.password)
                    setor = ler_setor(self.driver, processo)
                    if setor is None and "login" in self.driver.current_url:
                        raise PBdocIndisponivel("A sessão do PBdoc caiu e o novo login não resolveu.")
                return setor if setor is not None else SETOR_NAO_ENCONTRADO
            except FALHAS_NAVEGADOR as e:
                print(f"[AVISO] Um processo não abriu (tentativa {tentativa} de 2): {resumo(e)}")
                self.fechar()
                self.driver = abrir_sessao(self.username, self.password)
        return None


def buscar_setores_planilha_grande():
    """
    Para cada NF com nº de processo e ainda não paga, busca no PBdoc o setor atual e grava
    Localização e Atualizado em, em lotes de 50 linhas. Nada é apagado antes: se a execução
    cair no meio, as linhas que faltavam mantêm o valor anterior, com a data antiga.
    Retorna False em erro crítico, para o GitHub Actions marcar falha.
    """
    from sigcs_banco import Banco

    print("--- Robô de Busca PBdoc (Planilha Grande) ---")
    banco = Banco(publico=True)   # repositório público: erro do banco no log só com o tipo
    banco.iniciar()

    username = os.environ.get('PBDOC_USER')
    password = os.environ.get('PBDOC_PASS')

    if not username or not password:
        print("[ERRO CRÍTICO] Credenciais do PBdoc não encontradas nos Secrets.")
        banco.finalizar(False, mensagem="credenciais do PBdoc ausentes")
        return False

    if not GOOGLE_SHEET_URL:
        print("[ERRO CRÍTICO] Secret PBDOC_SHEET_URL (endereço da planilha) não configurado.")
        banco.finalizar(False, mensagem="PBDOC_SHEET_URL ausente")
        return False

    # --- 2. CONECTAR AO GOOGLE SHEETS E LER OS DADOS ---
    try:
        print("\n[INFO] Conectando ao Google Sheets...")
        gc = gspread.service_account(filename=CREDENTIALS_FILE)
        spreadsheet = na_planilha("abrir a planilha", gc.open_by_url, GOOGLE_SHEET_URL)
        worksheet = na_planilha("abrir a aba", lambda: spreadsheet.sheet1)
        print(f"[SUCESSO] Conexão estabelecida com a aba '{worksheet.title}'.")
        print("[INFO] Lendo todos os dados e mapeando colunas...")
        all_data = na_planilha("ler os dados", worksheet.get_all_values)
    except Exception as e:
        print(f"[ERRO CRÍTICO] Não foi possível ler a Planilha Google. Detalhe: {resumo(e)}")
        banco.finalizar(False, mensagem=f"planilha não lida: {resumo(e)}")
        return False

    headers = all_data[0] if all_data else []
    try:
        col_processo_idx = headers.index(COL_PROCESSO_HEADER)
        col_pular_idx = headers.index(COL_PULAR_HEADER)
        col_setor_idx = headers.index(COL_SETOR_HEADER)
        col_timestamp_idx = headers.index(COL_TIMESTAMP_HEADER)
    except ValueError as e:
        print(f"[ERRO CRÍTICO] Cabeçalho de coluna não encontrado: {e}. Verifique se os nomes na planilha e no script estão idênticos.")
        banco.finalizar(False, mensagem=f"cabeçalho não encontrado: {e}")
        return False

    letra_col_inicio = gspread.utils.rowcol_to_a1(1, col_setor_idx + 1)[:-1]
    letra_col_fim = gspread.utils.rowcol_to_a1(1, col_timestamp_idx + 1)[:-1]

    # --- 3. INICIAR O NAVEGADOR E FAZER LOGIN ---
    print("\n[INFO] Configurando o navegador Chrome para rodar na nuvem...")
    if PROXY_PBDOC:
        print(f"[INFO] O Chrome vai acessar o PBdoc pelo túnel {PROXY_PBDOC}.")
    print("[INFO] Realizando login no PBdoc...")
    try:
        sessao = SessaoPBdoc(username, password)
    except (LoginRecusado, PBdocIndisponivel) as e:
        print(f"[ERRO CRÍTICO] {e} A planilha não foi alterada.")
        banco.finalizar(False, mensagem=str(e)[:300])
        return False
    print("[SUCESSO] Login realizado com sucesso.")

    # --- 4. BUSCAR OS SETORES E GRAVAR EM LOTES ---
    updates_a_fazer = []
    setores_ja_buscados = {}  # processo repetido em várias NFs é buscado uma vez só
    consultados = repetidos = mantidos = limpos = nao_encontrados = ignorados = 0
    falhas_seguidas = 0
    concluido = False
    para_banco = []            # leituras ainda não gravadas no banco
    estado = {"banco_ok": True, "no_banco": 0}

    def descarregar_banco():
        if para_banco:
            ok = gravar_banco(banco, list(para_banco))
            estado["banco_ok"] = estado["banco_ok"] and ok
            if ok:
                estado["no_banco"] += len(para_banco)
            para_banco.clear()

    try:
        for index, row in enumerate(all_data[1:]):
            linha_atual_num = index + 2
            intervalo = f'{letra_col_inicio}{linha_atual_num}:{letra_col_fim}{linha_atual_num}'
            tem_colunas = len(row) > max(col_processo_idx, col_pular_idx)
            processo = row[col_processo_idx] if tem_colunas else ""
            pago = tem_colunas and row[col_pular_idx].strip().lower() == PALAVRA_PARA_PULAR.lower()

            if not processo or pago:
                if processo:
                    ignorados += 1
                # NF paga ou sem processo não tem localização: limpa o que sobrou de antes.
                if any(row[i].strip() for i in (col_setor_idx, col_timestamp_idx) if len(row) > i):
                    updates_a_fazer.append({'range': intervalo, 'values': [["", ""]]})
                    limpos += 1
            else:
                if processo in setores_ja_buscados:
                    resultado = setores_ja_buscados[processo]
                    repetidos += 1
                else:
                    resultado = sessao.buscar_setor(processo)
                    time.sleep(1)

                    if resultado is None:
                        mantidos += 1
                        falhas_seguidas += 1
                        print(f"[AVISO] A linha {linha_atual_num} fica com o valor anterior.")
                        if falhas_seguidas >= MAX_FALHAS_SEGUIDAS:
                            raise PBdocIndisponivel(f"{falhas_seguidas} processos seguidos não abriram no PBdoc.")
                        continue

                    falhas_seguidas = 0
                    consultados += 1
                    setores_ja_buscados[processo] = resultado
                    para_banco.append((" ".join(processo.split()), resultado, datetime.now(FUSO_HORARIO_LOCAL)))
                    if len(para_banco) >= LOTE_BANCO:
                        descarregar_banco()
                    if resultado == SETOR_NAO_ENCONTRADO:
                        nao_encontrados += 1
                    if consultados % 100 == 0:
                        print(f"[INFO] {consultados} processos consultados até agora...")

                timestamp_str = datetime.now(FUSO_HORARIO_LOCAL).strftime('%d/%m/%Y %H:%M:%S')
                updates_a_fazer.append({'range': intervalo, 'values': [[resultado, timestamp_str]]})

            if len(updates_a_fazer) >= TAMANHO_LOTE:
                enviar_lote(worksheet, updates_a_fazer)
                updates_a_fazer = []
                time.sleep(5)

        concluido = True
    except (LoginRecusado, PBdocIndisponivel) as e:
        print(f"\n[ERRO CRÍTICO] {e} As linhas que faltavam ficam com o valor anterior.")
    finally:
        print("\n[INFO] Fechando o navegador.")
        sessao.fechar()
        # Mesmo se algo falhar no meio, grava o que já foi buscado (banco primeiro: não depende da planilha).
        try:
            descarregar_banco()
        except Exception as e:
            estado["banco_ok"] = False
            print(f"[ERRO] Falha ao gravar no banco: {resumo(e)}")
        if updates_a_fazer:
            enviar_lote(worksheet, updates_a_fazer)

    # O log não mostra nº de processo nem setor (repositório público): só totais.
    print(f"[INFO] {consultados} processos consultados ({nao_encontrados} sem setor na página), {repetidos} NFs com "
          f"processo já consultado, {ignorados} NFs pagas ignoradas, {mantidos} mantidas com o valor anterior e {limpos} "
          f"localizações antigas limpas (NF paga ou sem processo).")
    if banco.ativo:
        print(f"[INFO] Banco: {estado['no_banco']} processos gravados" + ("." if estado["banco_ok"] else " (houve falha; ver acima)."))
        if not estado["banco_ok"]:
            banco.gravado = False
    banco_ok = banco.finalizar(concluido, linhas=estado["no_banco"],
                               mensagem=f"{consultados} processos consultados, {mantidos} mantidos"
                                        + ("" if concluido else "; execução interrompida"))
    if concluido:
        print("[SUCESSO] Processo concluído!")
    return concluido and (banco_ok or not banco.ativo)


if __name__ == "__main__":
    sys.exit(0 if buscar_setores_planilha_grande() else 1)
