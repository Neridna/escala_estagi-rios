import io
import json
import os
import re
import pandas as pd
import gspread
from playwright.sync_api import sync_playwright

PLANILHA_URL = "https://docs.google.com/spreadsheets/d/1ea2-jrtT8wdlhynjolIV4XJvdcY9XuPVofKB5-UxTh0/edit"

# Siglas que contam como instrutor disponível em cada turno
# (Ajuste se MR, M1 ou outra sigla não deve contar como turno de instrução)
CODIGOS_M = {"M", "M1", "MR"}
CODIGOS_T = {"T"}


def carregar_configuracoes():
    problemas = []
    gcp_creds = None

    raw_creds = os.environ.get("GCP_CREDENTIALS", "").strip()
    print(
        f"Diagnostico GCP_CREDENTIALS -> tamanho: {len(raw_creds)} | "
        f"comeca com '{{': {raw_creds.startswith('{')} | "
        f"termina com '}}': {raw_creds.endswith('}')} | "
        f"tem markdown (```): {raw_creds.startswith('```')} | "
        f"formato TOML ([...]): {raw_creds.startswith('[')}"
    )

    if not raw_creds:
        print("[ERRO] GCP_CREDENTIALS: VAZIA")
        problemas.append("GCP_CREDENTIALS (vazia)")
    elif raw_creds.startswith("```"):
        print("[ERRO] GCP_CREDENTIALS: contém crases (```)")
        problemas.append("GCP_CREDENTIALS (remova as crases ```)")
    elif raw_creds.startswith("[") or ("=" in raw_creds.splitlines()[0] and not raw_creds.startswith("{")):
        print("[ERRO] GCP_CREDENTIALS: está em formato TOML em vez de JSON")
        problemas.append("GCP_CREDENTIALS (use JSON, não TOML)")
    else:
        try:
            gcp_creds = json.loads(raw_creds)
            print("[OK] GCP_CREDENTIALS: JSON válido")
        except json.JSONDecodeError as e:
            print(f"[ERRO] GCP_CREDENTIALS: JSON inválido ({e.msg}, linha {e.lineno}, col {e.colno})")
            problemas.append(f"GCP_CREDENTIALS (JSON inválido: {e.msg})")

    variaveis = ("SITE_URL_LOGIN", "SITE_URL_ESCALA", "SITE_USUARIO", "SITE_SENHA")
    for nome_var in variaveis:
        valor = os.environ.get(nome_var, "").strip()
        if not valor:
            print(f"[ERRO] {nome_var}: VAZIA")
            problemas.append(f"{nome_var} (vazia)")
        elif nome_var.startswith("SITE_URL_") and not valor.startswith(("http://", "https://")):
            print(f"[ERRO] {nome_var}: falta http:// ou https://")
            problemas.append(f"{nome_var} (sem http:// ou https://)")
        else:
            print(f"[OK] {nome_var}: preenchida")

    if problemas:
        raise ValueError("Corrija estas variáveis no GitHub Actions: " + "; ".join(problemas))

    return (
        os.environ["SITE_URL_LOGIN"].strip(),
        os.environ["SITE_URL_ESCALA"].strip(),
        os.environ["SITE_USUARIO"].strip(),
        os.environ["SITE_SENHA"],
        gcp_creds,
    )


def extrair_tabela_do_site(url_login, url_escala, usuario, senha):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        # Passo A: Fazer login
        page.goto(url_login)
        page.fill("#saram", usuario)
        page.fill("#password", senha)
        page.press("#password", "Enter")
        page.wait_for_load_state("networkidle")

        # Passo B: Ir para a página da escala e clicar em "Buscar Escala"
        page.goto(url_escala)
        page.wait_for_load_state("networkidle")

        botao_buscar = page.get_by_role("button", name="Buscar Escala")
        if botao_buscar.count() > 0:
            botao_buscar.click()

        page.wait_for_selector("table", timeout=15000)

        # Passo C: Capturar o HTML da tabela
        html_tabela = page.locator("table").first.evaluate("el => el.outerHTML")
        browser.close()

    df = pd.read_html(io.StringIO(html_tabela))[0]
    return df


def processar_e_enviar_sheets(df_bruto, gcp_creds):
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
            siglas = set(re.findall(r"[A-Z0-9]+", str(valor).upper()))
            if siglas & CODIGOS_M:
                qtd_m += 1
            if siglas & CODIGOS_T:
                qtd_t += 1

        linhas.append([dia, qtd_m, qtd_t])

    if not linhas:
        raise ValueError(f"Nenhuma coluna de dia encontrada. Colunas lidas: {list(df_bruto.columns)}")

    linhas.sort(key=lambda item: item[0])

    gc = gspread.service_account_from_dict(gcp_creds)
    planilha = gc.open_by_url(PLANILHA_URL)
    aba = planilha.worksheet("Instrutores")

    aba.batch_clear(["A2:C32"])
    aba.update(values=linhas, range_name="A2", value_input_option="USER_ENTERED")
    print(f"Aba 'Instrutores' atualizada com sucesso! ({len(linhas)} dias processados)")


if __name__ == "__main__":
    url_login, url_escala, usuario, senha, gcp_creds = carregar_configuracoes()
    df_site = extrair_tabela_do_site(url_login, url_escala, usuario, senha)
    processar_e_enviar_sheets(df_site, gcp_creds)
