import json
import os
import re
import pandas as pd
import gspread
from playwright.sync_api import sync_playwright

variaveis = ("SITE_URL_LOGIN", "SITE_URL_ESCALA", "SITE_USUARIO", "SITE_SENHA", "GCP_CREDENTIALS")
problemas = []
for nome in variaveis:
    valor = os.environ.get(nome, "").strip()
    if not valor:
        print(f"[ERRO] {nome}: VAZIA")
        problemas.append(nome)
    elif nome.startswith("SITE_URL_") and not valor.startswith(("http://", "https://")):
        print(f"[ERRO] {nome}: falta http:// ou https://")
        problemas.append(nome)
    else:
        print(f"[OK] {nome}: preenchida")

if problemas:
    raise ValueError(f"Corrija estas variáveis no GitHub Actions: {', '.join(problemas)}")

# 1. Credenciais vindas dos Secrets do GitHub
SITE_URL_LOGIN = os.environ["SITE_URL_LOGIN"]
SITE_URL_ESCALA = os.environ["SITE_URL_ESCALA"]
SITE_USUARIO = os.environ["SITE_USUARIO"]
SITE_SENHA = os.environ["SITE_SENHA"]
raw_creds = os.environ.get("GCP_CREDENTIALS", "").strip()
if not raw_creds:
    raise ValueError(
        "A variável GCP_CREDENTIALS está VAZIA no GitHub Actions! "
        "Verifique o nome em Settings > Secrets and variables > Actions > Repository secrets "
        "e se a linha no atualizar.yml está: GCP_CREDENTIALS: ${{ secrets.GCP_CREDENTIALS }}"
    )
GCP_CREDS = json.loads(raw_creds)
PLANILHA_URL = "https://docs.google.com/spreadsheets/d/1ea2-jrtT8wdlhynjolIV4XJvdcY9XuPVofKB5-UxTh0/edit"

# 2. Siglas que contam como instrutor disponível em cada turno
# (Ajuste se MR, M1 ou outra sigla não deve contar como turno de instrução)
CODIGOS_M = {"M", "M1", "MR"}
CODIGOS_T = {"T", "R", "R1"}

def extrair_tabela_do_site():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        # Passo A: Fazer Login
        page.goto(SITE_URL_LOGIN)
        page.fill("#saram", SITE_USUARIO)
        page.fill("#password", SITE_SENHA)
        page.press("#password", "Enter")
        page.wait_for_load_state("networkidle")

        # Passo B: Ir para a página da escala e clicar em "Buscar Escala"
        page.goto(SITE_URL_ESCALA)
        page.wait_for_load_state("networkidle")

        # Garante que a tabela foi carregada após selecionar a função INSTRUTOR
        botao_buscar = page.get_by_role("button", name="Buscar Escala")
        if botao_buscar.count() > 0:
            botao_buscar.click()

        page.wait_for_selector("table", timeout=15000)

        # Passo C: Capturar o HTML da tabela
        html_tabela = page.locator("table").first.evaluate("el => el.outerHTML")
        browser.close()

    df = pd.read_html(html_tabela)[0]
    return df

def processar_e_enviar_sheets(df_bruto):
    # Achata cabeçalho caso venha em duas linhas
    if isinstance(df_bruto.columns, pd.MultiIndex):
        df_bruto.columns = [" ".join(str(c) for c in col).strip() for col in df_bruto.columns]
    else:
        df_bruto.columns = [str(c).strip() for c in df_bruto.columns]

    linhas = []
    for col in df_bruto.columns:
        # Extrai o número do dia no final do cabeçalho (ex.: "TER 01" -> 1)
        match = re.search(r"(\d{1,2})\s*$", col)
        if not match:
            continue

        dia = int(match.group(1))
        if not (1 <= dia <= 31):
            continue

        qtd_m = 0
        qtd_t = 0
        for valor in df_bruto[col].dropna():
            # Separa todas as siglas da célula (ex.: "M1 P" -> ["M1", "P"])
            siglas = set(re.findall(r"[A-Z0-9]+", str(valor).upper()))
            if siglas & CODIGOS_M:
                qtd_m += 1
            if siglas & CODIGOS_T:
                qtd_t += 1

        linhas.append([dia, qtd_m, qtd_t])

    if not linhas:
        raise ValueError(f"Nenhuma coluna de dia encontrada. Colunas lidas: {list(df_bruto.columns)}")

    # Ordena por dia (1 a 31)
    linhas.sort(key=lambda item: item[0])

    # Atualiza a aba Instrutores no Google Sheets
    gc = gspread.service_account_from_dict(GCP_CREDS)
    planilha = gc.open_by_url(PLANILHA_URL)
    aba = planilha.worksheet("Instrutores")

    aba.batch_clear(["A2:C32"])
    aba.update("A2", linhas, value_input_option="USER_ENTERED")
    print(f"Aba 'Instrutores' atualizada com sucesso! ({len(linhas)} dias processados)")

if __name__ == "__main__":
    for nome_var in ("SITE_URL_LOGIN", "SITE_URL_ESCALA", "SITE_USUARIO", "SITE_SENHA"):
    valor = os.environ.get(nome_var, "").strip()
    if not valor:
        raise ValueError(f"ERRO: a variável {nome_var} chegou VAZIA do GitHub Actions!")
    if nome_var.startswith("SITE_URL_") and not valor.startswith(("http://", "https://")):
        raise ValueError(f"ERRO: {nome_var} precisa começar com https:// ou http://")
    df_site = extrair_tabela_do_site()
    processar_e_enviar_sheets(df_site)
