import io
import json
import math
import pandas as pd
import streamlit as st
import gspread
from ortools.sat.python import cp_model

st.set_page_config(page_title="Gerador de Escala de Estagiários", layout="wide")
st.title("📅 Gerador de Escala de Estagiários")
st.caption("Conectado diretamente ao Google Drive / Sheets • Otimização com OR-Tools")

# ==========================================
# CONEXÃO COM O GOOGLE SHEETS / DRIVE
# ==========================================
@st.cache_resource
def conectar_google_sheets():
    # 1º: Tenta usar os Secrets do Streamlit Cloud (quando estiver online)
    if "gcp_service_account" in st.secrets:
        creds_dict = dict(st.secrets["gcp_service_account"])
        return gspread.service_account_from_dict(creds_dict)
    # 2º: Fallback para rodar localmente com o arquivo credenciais.json na pasta
    return gspread.service_account(filename="credenciais.json")

# ==========================================
# BARRA LATERAL: PLANILHA E REGRAS
# ==========================================
with st.sidebar:
    st.header("1. Planilha no Google Drive")
    # Você pode usar o Nome exato da planilha OU a URL completa dela
    identificador_planilha = st.text_input(
        "Nome ou URL da Planilha",
        value="https://docs.google.com/spreadsheets/d/1ea2-jrtT8wdlhynjolIV4XJvdcY9XuPVofKB5-UxTh0/edit"
    )
    if st.button("🔄 Recarregar dados do Drive"):
        st.cache_data.clear()

    st.divider()
    st.header("2. Regras da Escala")
    horas_turno = st.number_input("Duração de cada turno (horas)", value=7.5, step=0.5, min_value=1.0)
    carga_min = st.number_input("Carga horária mínima (h)", value=130, step=5)
    carga_max = st.number_input("Carga horária máxima (h)", value=150, step=5)
    max_dias_seguidos = st.number_input("Máx. dias trabalhados seguidos", value=6, min_value=1, max_value=14)
    min_folgas_apos_max = st.number_input("Mín. folgas após sequência máx.", value=2, min_value=1, max_value=7)
    max_folgas_seguidas = st.number_input("Máx. dias de folga seguidos", value=5, min_value=1, max_value=15)
    max_diff_mt = st.number_input("Diferença máxima entre turnos M e T", value=5, min_value=0, max_value=20)
    tempo_limite = st.slider("Tempo máximo de cálculo (s)", min_value=5, max_value=60, value=15)

    min_turnos = math.ceil(carga_min / horas_turno)
    max_turnos = math.floor(carga_max / horas_turno)
    st.info(
        f"Turnos no mês: **{min_turnos} a {max_turnos}** "
        f"({min_turnos * horas_turno:.1f}h a {max_turnos * horas_turno:.1f}h)"
    )

# ==========================================
# FUNÇÃO DO MOTOR DE OTIMIZAÇÃO (OR-TOOLS)
# ==========================================
def resolver_escala(
    estagiarios, df_inst, df_sol,
    min_t, max_t, max_seg, min_folga, max_folga, max_diff_mt, timeout_s
):
    instrutores_m = {int(r["Dia"]): int(r["Qtd_M"]) for _, r in df_inst.iterrows() if str(r.get("Dia", "")).strip() != ""}
    instrutores_t = {int(r["Dia"]): int(r["Qtd_T"]) for _, r in df_inst.iterrows() if str(r.get("Dia", "")).strip() != ""}
    num_dias = max(instrutores_m.keys())

    bloqueios = set()
    desejos_folga = set()
    for _, r in df_sol.iterrows():
        nome = str(r.get("Nome", "")).strip()
        dia_str = str(r.get("Dia", "")).strip()
        tipo = str(r.get("Tipo", "")).strip().upper()
        if not nome or not dia_str or not tipo:
            continue
        dia = int(dia_str)
        if nome in estagiarios and 1 <= dia <= num_dias:
            if tipo in ("FERIAS", "MISSAO"):
                bloqueios.add((nome, dia))
            elif tipo == "FOLGA":
                desejos_folga.add((nome, dia))

    model = cp_model.CpModel()
    x = {}
    trabalhou = {}

    for e in estagiarios:
        for d in range(1, num_dias + 1):
            for t in ("M", "T"):
                x[(e, d, t)] = model.NewBoolVar(f"x_{e}_{d}_{t}")
            trabalhou[(e, d)] = model.NewBoolVar(f"trab_{e}_{d}")
            model.Add(trabalhou[(e, d)] == x[(e, d, "M")] + x[(e, d, "T")])

    # Regra 1: Apenas 1 turno por dia
    for e in estagiarios:
        for d in range(1, num_dias + 1):
            model.Add(x[(e, d, "M")] + x[(e, d, "T")] <= 1)

    # Regra 2: Respeitar número de instrutores por turno/dia
    for d in range(1, num_dias + 1):
        model.Add(sum(x[(e, d, "M")] for e in estagiarios) <= instrutores_m[d])
        model.Add(sum(x[(e, d, "T")] for e in estagiarios) <= instrutores_t[d])

    # Bloqueios obrigatórios (Férias e Missões)
    for (e, d) in bloqueios:
        model.Add(trabalhou[(e, d)] == 0)

    # Regra 3: Total de turnos (carga horária mínima e máxima)
    for e in estagiarios:
        total = sum(trabalhou[(e, d)] for d in range(1, num_dias + 1))
        model.Add(total >= min_t)
        model.Add(total <= max_t)

    # Regra 4: Máximo de dias trabalhados seguidos
    for e in estagiarios:
        for d in range(1, num_dias - max_seg + 1):
            model.Add(sum(trabalhou[(e, d + i)] for i in range(max_seg + 1)) <= max_seg)

    # Regra 5: Mínimo de folgas após atingir sequência máxima
    for e in estagiarios:
        for d in range(1, num_dias - max_seg):
            bateu_max = model.NewBoolVar(f"max_{e}_{d}")
            soma_seq = sum(trabalhou[(e, d + i)] for i in range(max_seg))
            model.Add(soma_seq == max_seg).OnlyEnforceIf(bateu_max)
            model.Add(soma_seq <= max_seg - 1).OnlyEnforceIf(bateu_max.Not())
            for f in range(1, min_folga + 1):
                if d + max_seg - 1 + f <= num_dias:
                    model.Add(trabalhou[(e, d + max_seg - 1 + f)] == 0).OnlyEnforceIf(bateu_max)

    # Regra 6: Máximo de dias de folga seguidos (fora férias/missões)
    for e in estagiarios:
        for d in range(1, num_dias - max_folga + 1):
            janela = [d + i for i in range(max_folga + 1)]
            if not any((e, dia) in bloqueios for dia in janela):
                model.Add(sum(trabalhou[(e, dia)] for dia in janela) >= 1)

    # Regra 7: Diversificação entre turnos M e T (diferença máxima permitida)
    for e in estagiarios:
        total_m = sum(x[(e, d, "M")] for d in range(1, num_dias + 1))
        total_t = sum(x[(e, d, "T")] for d in range(1, num_dias + 1))
        model.Add(total_m - total_t <= max_diff_mt)
        model.Add(total_t - total_m <= max_diff_mt)

    # Objetivo: Maximizar o atendimento das folgas solicitadas
    folgas_atendidas = [1 - trabalhou[(e, d)] for (e, d) in desejos_folga]
    model.Maximize(sum(folgas_atendidas))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = float(timeout_s)
    status = solver.Solve(model)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None, solver.StatusName(status), num_dias, 0, len(desejos_folga)

    linhas = []
    for e in estagiarios:
        registro = {"Nome": e}
        total_m_val = 0
        total_t_val = 0
        for d in range(1, num_dias + 1):
            if (e, d) in bloqueios:
                registro[str(d)] = "BLQ"
            elif solver.Value(x[(e, d, "M")]) == 1:
                registro[str(d)] = "M"
                total_m_val += 1
            elif solver.Value(x[(e, d, "T")]) == 1:
                registro[str(d)] = "T"
                total_t_val += 1
            else:
                registro[str(d)] = "F"
        total_turnos = total_m_val + total_t_val
        registro["Total_M"] = total_m_val
        registro["Total_T"] = total_t_val
        registro["Total_Turnos"] = total_turnos
        registro["Carga_Horaria"] = total_turnos * horas_turno
        linhas.append(registro)

    atendidas = sum(1 for (e, d) in desejos_folga if solver.Value(trabalhou[(e, d)]) == 0)
    return pd.DataFrame(linhas), solver.StatusName(status), num_dias, atendidas, len(desejos_folga)

# ==========================================
# LEITURA E INTERFACE PRINCIPAL
# ==========================================
try:
    gc = conectar_google_sheets()
    if identificador_planilha.strip().startswith("http"):
        planilha = gc.open_by_url(identificador_planilha.strip())
    else:
        planilha = gc.open(identificador_planilha.strip())

    df_est = pd.DataFrame(planilha.worksheet("Estagiarios").get_all_records())
    df_inst = pd.DataFrame(planilha.worksheet("Instrutores").get_all_records())
    df_sol = pd.DataFrame(planilha.worksheet("Solicitacoes").get_all_records())
    estagiarios = [str(n).strip() for n in df_est["Nome"].tolist() if str(n).strip()]

    st.success(f"Conectado diretamente ao Drive: **{planilha.title}** ({len(estagiarios)} estagiários)")

    tab1, tab2, tab3, tab4 = st.tabs(["Estagiários", "Instrutores", "Solicitações", "Gerar Escala"])
    with tab1:
        st.dataframe(df_est, use_container_width=True, hide_index=True)
    with tab2:
        st.dataframe(df_inst, use_container_width=True, hide_index=True)
    with tab3:
        st.dataframe(df_sol, use_container_width=True, hide_index=True)

    with tab4:
        if st.button("🚀 Gerar Escala Automaticamente", type="primary"):
            with st.spinner("Calculando melhor combinação de turnos..."):
                df_res, status_nome, num_dias, atendidas, total_ped = resolver_escala(
                    estagiarios, df_inst, df_sol,
                    min_turnos, max_turnos,
                    max_dias_seguidos, min_folgas_apos_max, max_folgas_seguidas,
                    max_diff_mt, tempo_limite
                )
            if df_res is None:
                st.error(
                    f"Nenhuma solução encontrada ({status_nome}). "
                    "Tente flexibilizar a carga horária, a diferença M/T ou o número de instrutores."
                )
            else:
                st.session_state["df_escala"] = df_res
                st.session_state["status_escala"] = status_nome
                st.session_state["atendidas"] = (atendidas, total_ped)

        if "df_escala" in st.session_state:
            df_res = st.session_state["df_escala"]
            atend, tot_p = st.session_state["atendidas"]

            c1, c2, c3 = st.columns(3)
            c1.metric("Status", st.session_state["status_escala"])
            c2.metric("Estagiários escalados", len(df_res))
            c3.metric("Folgas solicitadas atendidas", f"{atend} / {tot_p}")

            st.dataframe(df_res, use_container_width=True, hide_index=True)

            col_a, col_b = st.columns(2)
            with col_a:
                if st.button("💾 Salvar direto na aba Escala_Gerada (Drive)"):
                    aba_out = planilha.worksheet("Escala_Gerada")
                    aba_out.clear()
                    cabecalho = [df_res.columns.tolist()]
                    dados = df_res.values.tolist()
                    aba_out.update("A1", cabecalho + dados, value_input_option="USER_ENTERED")
                    st.success("Escala salva diretamente na planilha do Google Drive!")

            with col_b:
                buffer = io.BytesIO()
                with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
                    df_est.to_excel(writer, sheet_name="Estagiarios", index=False)
                    df_inst.to_excel(writer, sheet_name="Instrutores", index=False)
                    df_sol.to_excel(writer, sheet_name="Solicitacoes", index=False)
                    df_res.to_excel(writer, sheet_name="Escala_Gerada", index=False)

                st.download_button(
                    label="📥 Baixar cópia em Excel (.xlsx)",
                    data=buffer.getvalue(),
                    file_name="escala_de_estagiarios_pronta.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )

except Exception as e:
    st.error(f"Erro ao conectar com o Google Drive: {e}")
    st.info(
        "Verifique se:\n"
        "1. O arquivo `credenciais.json` (local) ou os **Secrets** no Streamlit Cloud estão configurados.\n"
        "2. A planilha foi compartilhada como **Editor** com o e-mail da Service Account (`client_email`)."
    )
