import re
import sys
import time
import gspread
import os
import pytz
from datetime import datetime
from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

# --- 1. CONFIGURAÇÃO ---
LOGIN_URL = "https://pbdoc.pb.gov.br/siga/public/app/login"
PROCESSO_URL = "https://pbdoc.pb.gov.br/sigaex/app/expediente/doc/exibir?sigla={}"
# Endereço da planilha no Secret PJ_MEDICAS_SHEET_URL (o repositório é público).
GOOGLE_SHEET_URL = os.environ.get('PJ_MEDICAS_SHEET_URL', '').strip()
CREDENTIALS_FILE = 'credentials.json'
SELETOR_SETOR = 'a[href^="/siga/app/lotacao/exibir"] span'
SETOR_NAO_ENCONTRADO = "Setor não encontrado na página"
FUSO_HORARIO_LOCAL = pytz.timezone('America/Fortaleza')
TAMANHO_LOTE = 50

# --- SAÍDA PELO BRASIL ---
# O PBdoc só aceita conexões do Brasil. No GitHub Actions o Chrome sai por um túnel SSH até
# um servidor em São Paulo (ex.: socks5://127.0.0.1:1080). Sem a variável, conexão direta.
PROXY_PBDOC = os.environ.get('PBDOC_PROXY', '').strip()

# --- LAYOUT DAS ABAS ---
# Linha 1 = título, linha 2 = cabeçalho, processos a partir da linha 3.
LINHA_CABECALHO = 2
COL_PROCESSO = 1   # B
COL_SETOR = 2      # C
COL_TIMESTAMP = 3  # D
COL_SETOR_HEADER = "LOCALIZAÇÃO"
COL_TIMESTAMP_HEADER = "ATUALIZADO EM"
COL_PAGO_HEADER = "PAGO"
VALOR_PAGO = "TRUE"  # checkbox marcado

# Nº do PBdoc, ex.: PBS-PRC-2026/01748 ou PBS-OFN-2026/02546.
# Anotações na coluna B (ex.: "RECEBIDO DIA 02/09") não batem e são ignoradas.
PADRAO_PROCESSO = re.compile(r"^[A-Z]{2,5}-[A-Z]{2,5}-\d{4}/\d{3,6}$")


def normalizar(texto):
    return " ".join(texto.split()).upper()


def fazer_login(driver, username, password):
    driver.get(LOGIN_URL)
    WebDriverWait(driver, 10).until(EC.presence_of_element_located((By.NAME, "username"))).send_keys(username)
    driver.find_element(By.NAME, "password").send_keys(password)
    driver.find_element(By.CSS_SELECTOR, "button[type='submit']").click()
    WebDriverWait(driver, 15).until(EC.url_contains("mesa"))


def ler_setor(driver, processo):
    """Abre o processo no PBdoc e devolve o setor, ou None se não achar."""
    driver.get(PROCESSO_URL.format(processo))
    try:
        elemento_setor = WebDriverWait(driver, 10).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, SELETOR_SETOR))
        )
        return elemento_setor.text.strip()
    except TimeoutException:
        return None


def buscar_setor(driver, processo, username, password):
    setor = ler_setor(driver, processo)
    if setor is not None:
        return setor

    # Se o PBdoc voltou para a tela de login, a sessão caiu: loga de novo e
    # tenta mais uma vez, em vez de gravar "não encontrado" no resto da planilha.
    if "login" in driver.current_url:
        print("[AVISO] Sessão do PBdoc expirou. Fazendo login novamente...")
        fazer_login(driver, username, password)
        setor = ler_setor(driver, processo)
        if setor is not None:
            return setor
        if "login" in driver.current_url:
            raise RuntimeError("A sessão do PBdoc caiu e o novo login não resolveu.")

    return SETOR_NAO_ENCONTRADO


def enviar_lote(worksheet, updates_a_fazer, rotulo):
    print(f"\n[INFO] Enviando lote de {len(updates_a_fazer)} atualizações para a aba {rotulo}...")
    worksheet.batch_update(updates_a_fazer)
    print("[SUCESSO] Lote enviado.")


def processar_aba(worksheet, rotulo, driver, username, password, setores_ja_buscados, contagem):
    """Atualiza C e D de uma aba. Retorna False se a aba foi pulada.
    O log identifica a aba pelo número (rotulo), não pelo nome, e não mostra processos: o repositório é público."""
    nome_aba = rotulo
    print(f"\n=== Aba {rotulo} ===")

    all_data = worksheet.get_all_values()
    if len(all_data) < LINHA_CABECALHO:
        print(f"[AVISO] Aba {nome_aba} sem cabeçalho na linha {LINHA_CABECALHO}. Pulando.")
        return False

    headers = [normalizar(h) for h in all_data[LINHA_CABECALHO - 1]]

    # Trava de segurança: só grava em C e D se os cabeçalhos novos estiverem lá.
    # Numa aba sem essas colunas, C e D são checkboxes e seriam sobrescritos.
    if headers[COL_SETOR:COL_TIMESTAMP + 1] != [COL_SETOR_HEADER, COL_TIMESTAMP_HEADER]:
        print(f"[AVISO] Aba {nome_aba} não tem '{COL_SETOR_HEADER}' em C e '{COL_TIMESTAMP_HEADER}' em D. Pulando.")
        return False

    col_pago_idx = headers.index(COL_PAGO_HEADER) if COL_PAGO_HEADER in headers else None
    if col_pago_idx is None:
        print(f"[AVISO] Aba {nome_aba} sem coluna '{COL_PAGO_HEADER}': todos os processos serão consultados.")

    updates_a_fazer = []
    try:
        for index, row in enumerate(all_data[LINHA_CABECALHO:]):
            linha_atual_num = index + LINHA_CABECALHO + 1
            processo = row[COL_PROCESSO].strip().upper() if len(row) > COL_PROCESSO else ""

            if not PADRAO_PROCESSO.match(processo):
                continue

            if col_pago_idx is not None and len(row) > col_pago_idx and row[col_pago_idx].strip().upper() == VALOR_PAGO:
                contagem["pagos"] += 1
                continue

            if processo in setores_ja_buscados:
                resultado = setores_ja_buscados[processo]
            else:
                resultado = buscar_setor(driver, processo, username, password)
                setores_ja_buscados[processo] = resultado
                contagem["consultados"] += 1
                if resultado == SETOR_NAO_ENCONTRADO:
                    contagem["sem_setor"] += 1
                time.sleep(1)

            timestamp_str = datetime.now(FUSO_HORARIO_LOCAL).strftime('%d/%m/%Y %H:%M:%S')
            celula_setor = gspread.utils.rowcol_to_a1(linha_atual_num, COL_SETOR + 1)
            celula_timestamp = gspread.utils.rowcol_to_a1(linha_atual_num, COL_TIMESTAMP + 1)

            updates_a_fazer.append({
                'range': f'{celula_setor}:{celula_timestamp}',
                'values': [[resultado, timestamp_str]]
            })

            if len(updates_a_fazer) >= TAMANHO_LOTE:
                enviar_lote(worksheet, updates_a_fazer, rotulo)
                updates_a_fazer = []
                time.sleep(5)
    finally:
        # Mesmo se algo falhar no meio, grava o que já foi buscado nesta aba.
        if updates_a_fazer:
            enviar_lote(worksheet, updates_a_fazer, rotulo)

    return True


def atualizar_planilha_pj_medicas():
    """
    Mesma lógica do scraper_pbdoc.py, aplicada à planilha
    CONTROLE DOS PROCESSOS DE PJ MÉDICAS - HSGER. Percorre todas as abas:
    lê o processo na coluna B e grava o setor em C e a data/hora em D.
    Nada é apagado antes: processos pagos mantêm o que já está escrito.
    Retorna False em erro crítico, para o GitHub Actions marcar falha.
    """
    print("--- Robô de Busca PBdoc (PJ Médicas - HSGER) ---")

    username = os.environ.get('PBDOC_USER')
    password = os.environ.get('PBDOC_PASS')

    if not username or not password:
        print("[ERRO CRÍTICO] Credenciais do PBdoc não encontradas nos Secrets.")
        return False

    if not GOOGLE_SHEET_URL:
        print("[ERRO CRÍTICO] Secret PJ_MEDICAS_SHEET_URL (endereço da planilha) não configurado.")
        return False

    # --- 2. CONECTAR AO GOOGLE SHEETS ---
    try:
        print("\n[INFO] Conectando ao Google Sheets...")
        gc = gspread.service_account(filename=CREDENTIALS_FILE)
        spreadsheet = gc.open_by_url(GOOGLE_SHEET_URL)
        abas = spreadsheet.worksheets()
        print(f"[SUCESSO] Conexão estabelecida. {len(abas)} abas.")
    except Exception as e:
        print(f"[ERRO CRÍTICO] Não foi possível conectar à Planilha Google. Detalhe: {type(e).__name__}")
        return False

    # --- 3. INICIAR O NAVEGADOR E FAZER LOGIN ---
    print("\n[INFO] Configurando o navegador Chrome para rodar na nuvem...")
    chrome_options = webdriver.ChromeOptions()
    chrome_options.add_argument("--headless")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    if PROXY_PBDOC:
        print(f"[INFO] O Chrome vai acessar o PBdoc pelo túnel {PROXY_PBDOC}.")
        chrome_options.add_argument(f"--proxy-server={PROXY_PBDOC}")
    driver = webdriver.Chrome(options=chrome_options)

    try:
        print("[INFO] Realizando login no PBdoc...")
        fazer_login(driver, username, password)
        print("[SUCESSO] Login realizado com sucesso.")

        # --- 4. PERCORRER TODAS AS ABAS ---
        # Processo repetido (na mesma aba ou em outra) é buscado uma vez só.
        setores_ja_buscados = {}
        contagem = {"consultados": 0, "sem_setor": 0, "pagos": 0}
        abas_processadas = 0
        for numero, worksheet in enumerate(abas, start=1):
            if processar_aba(worksheet, f"{numero} de {len(abas)}", driver, username, password,
                             setores_ja_buscados, contagem):
                abas_processadas += 1
        print(f"\n[INFO] {contagem['consultados']} processos consultados ({contagem['sem_setor']} sem setor na página), "
              f"{contagem['pagos']} linhas pagas ignoradas.")
    finally:
        print("\n[INFO] Fechando o navegador.")
        driver.quit()

    if abas_processadas == 0:
        print(f"[ERRO CRÍTICO] Nenhuma aba tem '{COL_SETOR_HEADER}' em C e '{COL_TIMESTAMP_HEADER}' em D.")
        return False

    print(f"[SUCESSO] Processo concluído! {abas_processadas} de {len(abas)} abas atualizadas.")
    return True


if __name__ == "__main__":
    sys.exit(0 if atualizar_planilha_pj_medicas() else 1)
