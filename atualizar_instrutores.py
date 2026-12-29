import io
import json
import os
import re
import pandas as pd
import gspread
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

PLANILHA_URL = "https://docs.google.com/spreadsheets/d/1ea2-jrtT8wdlhynjolIV4XJvdcY9XuPVofKB5-UxTh0/edit"

# Siglas que contam como instrutor disponível em cada turno
# (Ajuste se MR, M1 ou outra sigla não deve contar como turno de instrução)
CODIGOS_M = {"M", "M1", "MR"}
CODIGOS_T = {"T"}


def carregar_configuracoes():
    problemas = []
    gcp_creds = None

    raw_creds = os.environ.get("GCP_CREDENTIALS", "").strip()
    if not raw_creds:
        problemas.append("GCP_CREDENTIALS (vazia)")
    else:
        try:
            gcp_creds = json.loads(raw_creds)
            print("[OK] GCP_CREDENTIALS: JSON válido")
        except json.JSONDecodeError as e:
            problemas.append(f"GCP_CREDENTIALS (JSON inválido: {e.msg})")

    for nome_var in ("SITE_URL_LOGIN", "SITE_URL_ESCALA", "SITE_USUARIO", "SITE_SENHA"):
        valor = os.environ.get(nome_var, "").strip()
        if not valor:
            problemas.append(f"{nome_var} (vazia)")
        elif nome_var.startswith("SITE_URL_") and not valor.startswith(("http://", "https://")):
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


def imprimir_diagnostico_pagina(page, etapa, url_login, url_escala):
    url_atual = page.url.rstrip("/")
    login_visivel = page.locator("#password").count() > 0 and page.locator("#password").first.is_visible()
    qtd_tables = page.locator("table").count()
    qtd_iframes = page.locator("iframe").count()
    qtd_selects = page.locator("select").count()
    botoes = page.locator("button, input[type='submit']").evaluate_all(
        "els => els.map(e => (e.innerText || e.value || '').trim()).filter(Boolean)"
    )
    print(f"--- DIAGNÓSTICO ({etapa}) ---")
    print(f"Título da página: {page.title()}")
    print(f"Ainda está na URL de login? {url_atual == url_login.rstrip('/')}")
    print(f"Está na URL da escala? {url_atual == url_escala.rstrip('/')}")
    print(f"Campo de senha (#password) visível? {login_visivel}")
    print(f"Quantidade de <table>: {qtd_tables} | <iframe>: {qtd_iframes} | <select>: {qtd_selects}")
    print(f"Botões visíveis: {botoes[:15]}")


def extrair_tabela_do_site(url_login, url_escala, usuario, senha):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1600, "height": 900})

        # Passo A: Fazer login
        page.goto(url_login, wait_until="domcontentloaded")
        page.wait_for_selector("#saram", timeout=15000)
        page.fill("#saram", usuario)
        page.fill("#password", senha)

        # Clica no botão de entrar se encontrar; senão pressiona Enter
        botao_login = page.locator(
            "button[type='submit'], button:has-text('Entrar'), button:has-text('Login'), "
            "button:has-text('Acessar'), input[type='submit']"
        )
        if botao_login.count() > 0:
            botao_login.first.click()
        else:
            page.press("#password", "Enter")

        page.wait_for_timeout(3000)
        try:
            page.wait_for_load_state("networkidle", timeout=10000)
        except PlaywrightTimeoutError:
            pass

        imprimir_diagnostico_pagina(page, "APÓS LOGIN", url_login, url_escala)

        # Passo B: Navegar até a página da escala (se já não redirecionou para lá)
        if page.url.rstrip("/") != url_escala.rstrip("/"):
            page.goto(url_escala, wait_until="domcontentloaded")
            page.wait_for_timeout(2000)
            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except PlaywrightTimeoutError:
                pass

        imprimir_diagnostico_pagina(page, "NA PÁGINA DA ESCALA (ANTES DE BUSCAR)", url_login, url_escala)

        # Se voltou para a tela de login, interrompe com mensagem clara
        if page.locator("#password").count() > 0 and page.locator("#password").first.is_visible():
            browser.close()
            raise RuntimeError(
                "O login não foi concluído (a página voltou para a tela de senha). "
                "Verifique o seletor do botão de login e as credenciais SITE_USUARIO/SITE_SENHA."
            )

        # Clica em "Buscar Escala" (funciona para <button>, <a> ou <div>)
        botao_buscar = page.get_by_text("Buscar Escala", exact=False)
        if botao_buscar.count() > 0:
            print("[OK] 'Buscar Escala' encontrado. Clicando...")
            botao_buscar.first.click()
            page.wait_for_timeout(3000)
            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except PlaywrightTimeoutError:
                pass
        else:
            print("[AVISO] Texto 'Buscar Escala' não encontrado antes de aguardar a tabela.")

        # Aguarda a tabela aparecer (com diagnóstico detalhado se der timeout)
        try:
            page.wait_for_selector("table", timeout=20000)
        except PlaywrightTimeoutError:
            imprimir_diagnostico_pagina(page, "APÓS TIMEOUT DA TABELA", url_login, url_escala)
            resumo_tela = " | ".join(
                linha.strip()
                for linha in page.locator("body").inner_text().splitlines()
                if linha.strip()
            )[:600]
            print(f"Resumo visível da página: {resumo_tela}")

            selects = page.locator("select")
            for i in range(selects.count()):
                try:
                    opcoes = selects.nth(i).locator("option").all_inner_texts()
                    print(f"Select #{i}: {opcoes[:8]}")
                except Exception:
                    pass
            browser.close()
            raise

        html_tabela = page.locator("table").first.evaluate("el => el.outerHTML")
        browser.close()

    df = pd.read_html(io.StringIO(html_tabela))[0]
    return df


def processar_e_enviar_sheets(df_bruto, gcp_creds):
    if isinstance(df_bruto.columns, pd.MultiIndex):
        df_bruto.columns = [" ".join(str(c) for c in col).strip() for col in df_bruto.columns]
    else:
        df_bruto.columns = [str(c).strip() for c in df_bruto.columns]

    linhas = []
    for col in df_bruto.columns:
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
