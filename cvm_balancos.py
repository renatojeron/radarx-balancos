#!/usr/bin/env python3
"""Radar X · leitor de balanços da CVM.
Baixa ITR, DFP, FCA e cadastro (dados abertos da CVM) e gera um balancos.json pequeno,
com os últimos 12 trimestres de cada empresa, em R$ mil. Só usa a biblioteca padrão.

Uso:  python cvm_balancos.py --saida balancos.json [--ano 2026]
"""
import argparse, csv, datetime as dt, io, json, re, sys, time, unicodedata, urllib.request, urllib.error, zipfile

BASE = "https://dados.cvm.gov.br/dados/CIA_ABERTA"
URL_ITR = BASE + "/DOC/ITR/DADOS/itr_cia_aberta_{ano}.zip"
URL_DFP = BASE + "/DOC/DFP/DADOS/dfp_cia_aberta_{ano}.zip"
URL_FCA = BASE + "/DOC/FCA/DADOS/fca_cia_aberta_{ano}.zip"
URL_CAD = BASE + "/CAD/DADOS/cad_cia_aberta.csv"

CONTAS = {
    "dre": {"3.01", "3.05", "3.11", "3.11.01"},
    "bpa": {"1.01.01", "1.01.02"},
    "bpp": {"2.01.04", "2.02.01", "2.03", "2.03.09"},
    "dfc": {"6.01", "6.02"},
}
ARQ = {"dre": ["DRE"], "bpa": ["BPA"], "bpp": ["BPP"], "dfc": ["DFC_MI", "DFC_MD"]}


def norm(s):
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower().strip()


def num(s):
    s = (s or "").strip()
    if not s:
        return None
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def data(s):
    try:
        return dt.date.fromisoformat((s or "").strip()[:10])
    except ValueError:
        return None


def baixar(url, tentativas=3):
    for i in range(tentativas):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "radarx-balancos/1.0"})
            with urllib.request.urlopen(req, timeout=180) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
        except Exception:
            pass
        time.sleep(3 * (i + 1))
    print("falha ao baixar", url, file=sys.stderr)
    return None


def linhas(zf, nome):
    with zf.open(nome) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="latin-1", newline=""), delimiter=";")


def membro(zf, chave, sufixo):
    """Acha o arquivo cujo nome contém _<chave>_<sufixo>_ (ex.: _DRE_con_)."""
    alvo = "_%s_%s_" % (chave.lower(), sufixo)
    for n in zf.namelist():
        if alvo in n.lower():
            return n
    return None


def carrega_demo(zf, tipo, D):
    """D[cnpj][tipo][dt_refer] = {'ver', 'ctas': {cd: {'nome', 'v': {(ini, fim): valor}}}, 'orig'}"""
    for suf in ("con", "ind"):
        for chave in ARQ[tipo]:
            nome = membro(zf, chave, suf)
            if not nome:
                continue
            tmp = {}
            for r in linhas(zf, nome):
                if not norm(r.get("ORDEM_EXERC")).startswith("ultimo"):
                    continue
                cd = (r.get("CD_CONTA") or "").strip()
                if cd not in CONTAS[tipo]:
                    continue
                v = num(r.get("VL_CONTA"))
                if v is None:
                    continue
                fator = 1.0 if norm(r.get("ESCALA_MOEDA")) == "mil" else 0.001
                cnpj, ref = r["CNPJ_CIA"].strip(), (r.get("DT_REFER") or "").strip()
                try:
                    ver = int(r.get("VERSAO") or 1)
                except ValueError:
                    ver = 1
                reg = tmp.get((cnpj, ref))
                if reg is None or ver > reg["ver"]:
                    reg = tmp[(cnpj, ref)] = {"ver": ver, "ctas": {}, "nome": r.get("DENOM_CIA", ""), "cvm": r.get("CD_CVM", "")}
                elif ver < reg["ver"]:
                    continue
                c = reg["ctas"].setdefault(cd, {"nome": r.get("DS_CONTA", ""), "v": {}})
                c["v"][((r.get("DT_INI_EXERC") or "").strip(), (r.get("DT_FIM_EXERC") or ref).strip())] = v * fator
            for (cnpj, ref), reg in tmp.items():
                dest = D.setdefault(cnpj, {}).setdefault(tipo, {})
                # consolidado tem prioridade sobre individual; versão maior vence dentro do mesmo tipo
                if ref not in dest or (dest[ref]["orig"] == suf and reg["ver"] > dest[ref]["ver"]):
                    dest[ref] = dict(reg, orig=suf)
            if tmp:
                break  # achou DFC_MI: não precisa de DFC_MD


def carrega_recebimentos(zf, prefixo, R):
    # só o arquivo principal (ex.: itr_cia_aberta_2026.csv) tem DT_RECEB; os de DRE/BPA/... não podem sobrescrever
    padrao = re.compile(r"(^|/)%s_cia_aberta_\d{4}\.csv$" % prefixo)
    for n in zf.namelist():
        if not padrao.search(n.lower()):
            continue
        for r in linhas(zf, n):
            receb = (r.get("DT_RECEB") or "").strip()
            if not receb:
                continue
            try:
                ver = int(r.get("VERSAO") or 1)
            except ValueError:
                ver = 1
            k = (r["CNPJ_CIA"].strip(), (r.get("DT_REFER") or "").strip())
            if k not in R or ver >= R[k][0]:
                R[k] = (ver, receb)


def periodos(dados_tipo):
    """Junta todos os (ini, fim) -> valor de cada conta, de todos os documentos da empresa."""
    out = {}
    for ref, reg in dados_tipo.items():
        for cd, c in reg["ctas"].items():
            for (ini, fim), v in c["v"].items():
                out.setdefault(cd, {})[(ini, fim)] = v
    return out


def trimestral(per):
    """De períodos (ini, fim)->valor tira o valor de cada trimestre. Acumulados são diferenciados."""
    q = {}
    itens = [(data(i), data(f), v) for (i, f), v in per.items() if data(f)]
    for ini, fim, v in itens:
        if ini and 80 <= (fim - ini).days <= 100:
            q[fim] = v
    for ini, fim, v in itens:
        if fim in q or not ini:
            continue
        if (fim - ini).days <= 100:
            q[fim] = v
            continue
        ant = [(f2, v2) for i2, f2, v2 in itens if i2 == ini and 80 <= (fim - f2).days <= 100]
        if ant:
            q[fim] = v - ant[0][1]
    return q


def ponto(dados_tipo, ref, cd):
    reg = dados_tipo.get(ref)
    if not reg or cd not in reg["ctas"]:
        return None
    vs = [v for (i, f), v in reg["ctas"][cd]["v"].items() if f == ref]
    return vs[0] if vs else None


def nome_conta(dados_tipo, ref, cd):
    reg = dados_tipo.get(ref)
    return norm(reg["ctas"][cd]["nome"]) if reg and cd in reg["ctas"] else ""


def soma(*xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) if xs else None


def r0(x):
    return None if x is None else int(round(x))


FINANCEIRAS = ("banco", "seguradora", "intermedia", "previd", "capitaliza", "corretora", "bolsa", "securitiz")


def empresa(d, receb, cad):
    dre, bpa, bpp, dfc = (d.get(k, {}) for k in ("dre", "bpa", "bpp", "dfc"))
    setor = norm(cad.get("setor", ""))
    nome31 = ""
    for ref in sorted(dre, reverse=True):
        nome31 = nome_conta(dre, ref, "3.01")
        if nome31:
            break
    financeira = any(p in setor for p in FINANCEIRAS) or any(p in nome31 for p in ("intermedia", "premio"))
    qd = {cd: trimestral(p) for cd, p in periodos(dre).items()}
    qf = {cd: trimestral(p) for cd, p in periodos(dfc).items()}
    fins = sorted({f for q in qd.values() for f in q} | {data(r) for r in bpp if data(r)}, reverse=True)[:12]
    tri = []
    for f in fins:
        ref = f.isoformat()
        divs = []
        for cd in ("2.01.04", "2.02.01"):
            v = ponto(bpp, ref, cd)
            nm = nome_conta(bpp, ref, cd)
            if v is not None and ("empr" in nm or "financ" in nm):
                divs.append(v)
        pl, plnc = ponto(bpp, ref, "2.03"), ponto(bpp, ref, "2.03.09")
        t = {
            "fim": ref,
            "rec": r0(qd.get("3.01", {}).get(f)), "ebit": r0(qd.get("3.05", {}).get(f)),
            "lucro": r0(qd.get("3.11", {}).get(f)), "lucroC": r0(qd.get("3.11.01", {}).get(f)),
            "caixa": r0(soma(ponto(bpa, ref, "1.01.01"), ponto(bpa, ref, "1.01.02"))),
            "divB": r0(soma(*divs)) if divs else None,
            "pl": r0(pl), "plC": r0(pl - (plnc or 0)) if pl is not None else None,
            "fco": r0(qf.get("6.01", {}).get(f)), "fci": r0(qf.get("6.02", {}).get(f)),
            "recebido": (receb.get((cad["cnpj"], ref)) or (0, ""))[1],
        }
        tri.append(t)
    return {"nome": cad.get("nome", ""), "cvm": cad.get("cvm", ""), "setor": cad.get("setor", ""), "financeira": financeira, "tri": tri}


def tickers_fca(zf, T):
    nome = next((n for n in zf.namelist() if "valor_mobiliario" in n.lower()), None)
    if not nome:
        return
    melhor = {}
    for r in linhas(zf, nome):
        cnpj = (r.get("CNPJ_Companhia") or r.get("CNPJ_CIA") or "").strip()
        cod = (r.get("Codigo_Negociacao") or "").upper()
        ref = (r.get("Data_Referencia") or "")
        for tk in re.findall(r"[A-Z]{4}\d{1,2}", cod):
            if not r.get("Data_Fim_Negociacao"):
                if tk not in melhor or ref >= melhor[tk][0]:
                    melhor[tk] = (ref, cnpj)
    for tk, (ref, cnpj) in melhor.items():
        T.setdefault(tk, cnpj)


def construir(abrir, ano, anos=4):
    D, R, T = {}, {}, {}
    for a in range(ano - anos + 1, ano + 1):
        for url, tipo, pref in ((URL_ITR, "ITR", "itr"), (URL_DFP, "DFP", "dfp")):
            b = abrir(url.format(ano=a))
            if not b:
                continue
            zf = zipfile.ZipFile(io.BytesIO(b))
            for t in ("dre", "bpa", "bpp", "dfc"):
                carrega_demo(zf, t, D)
            carrega_recebimentos(zf, pref, R)
            print(tipo, a, "ok", file=sys.stderr)
    for a in (ano, ano - 1):
        b = abrir(URL_FCA.format(ano=a))
        if b:
            tickers_fca(zipfile.ZipFile(io.BytesIO(b)), T)
    cad = {}
    b = abrir(URL_CAD)
    if b:
        for r in csv.DictReader(io.TextIOWrapper(io.BytesIO(b), encoding="latin-1", newline=""), delimiter=";"):
            cad[r["CNPJ_CIA"].strip()] = {"cnpj": r["CNPJ_CIA"].strip(), "nome": r.get("DENOM_SOCIAL", ""), "cvm": r.get("CD_CVM", ""), "setor": r.get("SETOR_ATIV", "")}
    emp = {}
    usados = set(T.values())
    for cnpj in usados:
        if cnpj not in D:
            continue
        c = cad.get(cnpj, {"cnpj": cnpj})
        c = dict(c, cnpj=cnpj, nome=c.get("nome") or next((reg["nome"] for reg in D[cnpj].get("dre", {}).values()), ""))
        e = empresa(D[cnpj], R, c)
        if e["tri"]:
            emp[cnpj] = e
    return {"versao": 1, "geradoEm": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "fonte": "CVM dados abertos (ITR, DFP, FCA, cadastro)", "unidade": "R$ mil",
            "tickers": {tk: c for tk, c in sorted(T.items()) if c in emp}, "empresas": emp}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--saida", default="balancos.json")
    ap.add_argument("--ano", type=int, default=dt.date.today().year)
    a = ap.parse_args()
    out = construir(baixar, a.ano)
    if len(out["empresas"]) < 50:
        print("poucas empresas (%d): abortando para não publicar um arquivo vazio" % len(out["empresas"]), file=sys.stderr)
        sys.exit(1)
    with open(a.saida, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print("empresas:", len(out["empresas"]), "tickers:", len(out["tickers"]), file=sys.stderr)


if __name__ == "__main__":
    main()
