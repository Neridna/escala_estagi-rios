import io
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
import pandas as pd
import gspread
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

PLANILHA_URL = "https://docs.google.com/spreadsheets/d/1ea2-jrtT8wdlhynjolIV4XJvdcY9XuPVofKB5-UxTh0/edit"

# Siglas que contam como instrutor disponível em cada turno
# (Ajuste se MR, M1 ou outra sigla não deve contar como turno de instrução)
CODIGOS_M = {"M", "M1", "MR"}
CODIGOS_T = {"T", "R", "R1"}

# Filtros da página de consulta de escalas
# Deixe MES_ALVO = "" para automático (a partir do dia 20 busca o próximo mês; antes disso, o mês atual).
# Para testar um mês específico (ex.: dezembro de 2026), use "2026-12".
MES_ALVO = "2026-12"
ESCALA_DESEJADA = ""          # Ex.: "12 DEZEMBRO 2026" ou "" para a primeira escala válida do mês
FASE_DESEJADA = "Definitiva"
FUNCAO_DESEJADA = "INSTRUTOR"

MESES_PT = {
    1: "JANEIRO", 2: "FEVEREIRO", 3: "MARÇO", 4: "ABRIL",
    5: "MAIO", 6: "JUNHO", 7: "JULHO", 8: "AGOSTO",
    9: "SETEMBRO", 10: "OUTUBRO", 11: "NOVEMBRO", 12: "DEZEMBRO",
}


def calcular_mes_alvo():
    if MES_ALVO.strip():
        valor = MES_ALVO.strip()
        if not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", valor):
            raise ValueError(f"MES_ALVO inválido: '{valor}'. Use o formato AAAA-MM (ex.: 2026-12).")
        return valor

    agora_br = datetime.now(timezone(timedelta(hours=-3)))
    ano, mes = agora_br.year, agora_br.month
    if agora_br.day >= 20:
        mes += 1
        if mes == 13:
            mes = 1
            ano += 1
    return f"{ano:04d}-{mes:02d}"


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


def aguardar_rede(page, espera_ms=1500):
    page.wait_for_timeout(espera_ms)
    try:
        page.wait_for_load_state("networkidle", timeout=10000)
    except PlaywrightTimeoutError:
        pass


def listar_opcoes_select(select_locator):
    return select_locator.evaluate(
        """el => Array.from(el.options).map(o => ({
            value: o.value,
            text: (o.textContent || '').trim(),
            disabled: o.disabled
        }))"""
    )


def imprimir_diagnostico_filtros(page, etapa):
    inputs = page.locator("input").evaluate_all(
        "els => els.map(e => ({type: e.type, id: e.id, name: e.name, placeholder: e.placeholder, value: e.value}))"
    )
    selects = page.locator("select")
    qtd_selects = selects.count()
    qtd_tables = page.locator("table").count()
    botoes = page.locator("button, input[type='submit']").evaluate_all(
        "els => els.map(e => (e.innerText || e.value || '').trim()).filter(Boolean)"
    )
    print(f"--- DIAGNÓSTICO ({etapa}) ---")
    print(f"Inputs: {inputs}")
    print(f"Selects: {qtd_selects} | Tables: {qtd_tables} | Botões: {botoes[:15]}")
    for i in range(qtd_selects):
        opcoes = listar_opcoes_select(selects.nth(i))
        print(f"  Select #{i} opções: {[o['text'] for o in opcoes[:12]]}")


def esperar_e_escolher_opcao(
    page, select_locator, termo_preferido="", textos_alternativos=(),
    nome_campo="filtro", timeout_s=12
):
    limite = time.time() + timeout_s
    opcoes = []
    validas = []

    while time.time() < limite:
        opcoes = listar_opcoes_select(select_locator)
        validas = [
            o for o in opcoes
            if not o["disabled"]
            and o["value"].strip() != ""
            and "selecione" not in o["text"].lower()
        ]
        if validas:
            break
        page.wait_for_timeout(500)

    print(f"Opções em '{nome_campo}': {[o['text'] for o in opcoes[:15]]}")
    if not validas:
        raise RuntimeError(
            f"Nenhuma opção válida apareceu em '{nome_campo}' após {timeout_s}s. "
            f"Opções encontradas: {[o['text'] for o in opcoes]}"
        )

    alvo = None
    if termo_preferido:
        t_up = termo_preferido.strip().upper()
        alvo = next((o for o in validas if o["text"].strip().upper() == t_up), None)
        if not alvo:
            alvo = next((o for o in validas if t_up in o["text"].strip().upper()), None)
        if not alvo:
            raise RuntimeError(
                f"Opção '{termo_preferido}' não encontrada em '{nome_campo}'. "
                f"Disponíveis: {[o['text'] for o in validas]}"
            )

    if not alvo and textos_alternativos:
        for alt in textos_alternativos:
            a_up = alt.strip().upper()
            alvo = next((o for o in validas if a_up in o["text"].strip().upper()), None)
            if alvo:
                break

    if not alvo:
        alvo = validas[0]

    print(f"[OK] Selecionando '{alvo['text']}' em '{nome_campo}'")
    select_locator.select_option(value=alvo["value"])


def navegar_com_tentativas(page, url, descricao, tentativas=3, timeout_ms=60000):
    ultimo_erro = None
    for tentativa in range(1, tentativas + 1):
        try:
            print(f"Abrindo {descricao} (tentativa {tentativa}/{tentativas})...")
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            return
        except PlaywrightTimeoutError as e:
            ultimo_erro = e
            print(f"[AVISO] Timeout ao abrir {descricao} na tentativa {tentativa}/{tentativas}.")
            if tentativa < tentativas:
                time.sleep(5 * tentativa)
    raise ultimo_erro


def extrair_tabela_do_site(url_login, url_escala, usuario, senha):
    mes_alvo = calcular_mes_alvo()
    ano_num, mes_num = map(int, mes_alvo.split("-"))
    nome_mes_pt = MESES_PT[mes_num]
    print(f"Mês/ano alvo para consulta: {mes_alvo} ({nome_mes_pt}/{ano_num})")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1600, "height": 900})

        # Passo A: Fazer login
        navegar_com_tentativas(page, url_login, "tela de login")
        page.wait_for_selector("#saram", timeout=30000)
        page.fill("#saram", usuario)
        page.fill("#password", senha)

        botao_login = page.locator(
            "button[type='submit'], button:has-text('Entrar'), button:has-text('Login'), "
            "button:has-text('Acessar'), input[type='submit']"
        )
        if botao_login.count() > 0:
            botao_login.first.click()
        else:
            page.press("#password", "Enter")

        aguardar_rede(page, espera_ms=3000)

      # Passo B: Ir para a página da escala
        if page.url.rstrip("/") != url_escala.rstrip("/"):
            navegar_com_tentativas(page, url_escala, "página da escala")
            aguardar_rede(page, espera_ms=2000)

        if page.locator("#password").count() > 0 and page.locator("#password").first.is_visible():
            browser.close()
            raise RuntimeError("O login não foi concluído (a página voltou para a tela de senha).")

        # Passo C: Preencher "Selecione mês e ano" para exibir os próximos filtros
        try:
            campo_mes = page.locator("input[type='month']")
            campo_mes.wait_for(state="visible", timeout=15000)
        except PlaywrightTimeoutError:
            imprimir_diagnostico_filtros(page, "SEM input[type='month']")
            browser.close()
            raise RuntimeError("Campo de mês/ano (input[type='month']) não foi encontrado na página.")

        campo_mes.fill(mes_alvo)
        campo_mes.press("Tab")
        print(f"[OK] Campo mês/ano preenchido com: {mes_alvo}")
        aguardar_rede(page, espera_ms=2000)

        # Passo D: Aguardar e preencher Escala (#0), Fase (#1) e Função (#2)
        try:
            page.wait_for_selector("select", timeout=15000)
        except PlaywrightTimeoutError:
            imprimir_diagnostico_filtros(page, "APÓS PREENCHER MÊS/ANO (SEM SELECTS)")
            browser.close()
            raise RuntimeError(
                f"Nenhum filtro apareceu após preencher '{mes_alvo}'. "
                "Se a escala do próximo mês ainda não estiver publicada, "
                "teste mudando MES_ALVO = '2026-12' no topo do arquivo."
            )

        selects = page.locator("select")
        esperar_e_escolher_opcao(
            page,
            selects.nth(0),
            termo_preferido=ESCALA_DESEJADA,
            textos_alternativos=(nome_mes_pt, f"{mes_num:02d}"),
            nome_campo="Selecione a escala",
        )
        aguardar_rede(page, espera_ms=2000)

        if selects.count() < 2:
            try:
                page.wait_for_function("() => document.querySelectorAll('select').length >= 2", timeout=10000)
            except PlaywrightTimeoutError:
                imprimir_diagnostico_filtros(page, "APÓS SELECIONAR ESCALA")
                browser.close()
                raise RuntimeError("O filtro 'Fase da escala' não apareceu.")

        esperar_e_escolher_opcao(
            page,
            selects.nth(1),
            termo_preferido=FASE_DESEJADA,
            nome_campo="Fase da escala",
        )
        aguardar_rede(page, espera_ms=2000)

        if selects.count() < 3:
            try:
                page.wait_for_function("() => document.querySelectorAll('select').length >= 3", timeout=10000)
            except PlaywrightTimeoutError:
                imprimir_diagnostico_filtros(page, "APÓS SELECIONAR FASE")
                browser.close()
                raise RuntimeError("O filtro 'Selecione a função' não apareceu.")

        esperar_e_escolher_opcao(
            page,
            selects.nth(2),
            termo_preferido=FUNCAO_DESEJADA,
            nome_campo="Selecione a função",
        )
        aguardar_rede(page, espera_ms=1500)

        # Passo E: Clicar em "Buscar Escala"
        botao_buscar = page.get_by_role("button", name=re.compile(r"Buscar Escala", re.I))
        if botao_buscar.count() == 0:
            botao_buscar = page.get_by_text(re.compile(r"Buscar Escala", re.I))

        if botao_buscar.count() > 0:
            print("[OK] Clicando em 'Buscar Escala'...")
            botao_buscar.first.click()
            aguardar_rede(page, espera_ms=3000)
        else:
            imprimir_diagnostico_filtros(page, "SEM BOTÃO BUSCAR ESCALA")
            browser.close()
            raise RuntimeError("Botão 'Buscar Escala' não apareceu após preencher os filtros.")

        # Passo F: Capturar a tabela
        try:
            page.wait_for_selector("table", timeout=20000)
        except PlaywrightTimeoutError:
            imprimir_diagnostico_filtros(page, "APÓS CLICAR EM BUSCAR ESCALA (TIMEOUT TABELA)")
            browser.close()
            raise

        html_tabela = page.locator("table").first.evaluate("el => el.outerHTML")
        browser.close()

    # Evita que siglas em tags vizinhas (ex.: <span>M1</span><span>P</span>) grudem como "M1P"
    html_limpo = re.sub(r">\s*<", "> <", html_tabela)
    df = pd.read_html(io.StringIO(html_limpo))[0]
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
