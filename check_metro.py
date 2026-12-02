#!/usr/bin/env python3
"""
Metro do Porto watcher — um email por execução, GTFS tem prioridade.
  1) GTFS: calcula a hora do teu metro; avisa com a hora nova quando MUDA
     (alterações permanentes).
  2) Página 337: quando aparece um PDF de horário novo, confirma se é de
     DIAS ÚTEIS e, se for, EXTRAI a tua hora real desse PDF (alterações
     temporárias de obras, que o GTFS não reflete). Se não conseguir ler o
     PDF, avisa à mesma com o link ("vai verificar"). Nunca fica em silêncio.
Regra anti-spam: se o GTFS mudou, manda só o email do GTFS.
Requisitos: stdlib + PyMuPDF (pip install pymupdf) para ler os PDFs.
"""
import csv, io, json, os, re, smtplib, sys, zipfile, datetime, unicodedata
import urllib.request
from urllib.parse import urljoin
from email.message import EmailMessage

PAGE_URL   = os.environ.get("METRO_PAGE_URL", "https://www.metrodoporto.pt/pages/337")
GTFS_URL   = os.environ.get("METRO_GTFS_URL", "").strip()
WATCH_URL  = os.environ.get("METRO_WATCH_URL", "https://www.metrodoporto.pt/pages/337").strip()
STOP_NAME  = os.environ.get("METRO_STOP", "").strip()
HEADSIGN   = os.environ.get("METRO_HEADSIGN", "").strip()
LINE       = os.environ.get("METRO_LINE", "").strip()
WIN_START  = os.environ.get("METRO_WINDOW_START", "07:45")
WIN_END    = os.environ.get("METRO_WINDOW_END", "08:45")
STATE_FILE = os.environ.get("METRO_STATE_FILE", "state.json")
UA = {"User-Agent": "Mozilla/5.0 (metro-watch; +github-actions)"}

def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower().strip()
def mins(t): h, m = t.split(":")[:2]; return int(h)*60 + int(m)
def fetch(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=90) as r: return r.read()

def discover_gtfs_url(page_url):
    html = fetch(page_url).decode("utf-8", "replace")
    m = re.search(r'href="([^"]*gtfs[^"]*\.zip|[^"]*google_transit[^"]*\.zip)"', html, re.I)
    if not m: raise RuntimeError("Não encontrei o link do GTFS na página.")
    return urljoin(page_url, m.group(1))
def fetch_pdf_links(url):
    html = fetch(url).decode("utf-8", "replace")
    return sorted({urljoin(url, h) for h in re.findall(r'href="([^"]+\.pdf)"', html, re.I)})

# ---------- GTFS ----------
def load_gtfs(data):
    z = zipfile.ZipFile(io.BytesIO(data)); names = set(z.namelist()); tables = {}
    for t in ["stops","routes","trips","stop_times","calendar","calendar_dates"]:
        fn = t + ".txt"
        if fn in names:
            with z.open(fn) as f:
                tables[t] = list(csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")))
        else: tables[t] = []
    return tables
def active_services(tables, date):
    ymd = date.strftime("%Y%m%d")
    wd = ["monday","tuesday","wednesday","thursday","friday","saturday","sunday"][date.weekday()]
    active = set()
    for row in tables["calendar"]:
        if row.get("start_date","") <= ymd <= row.get("end_date","") and row.get(wd)=="1":
            active.add(row["service_id"])
    for row in tables["calendar_dates"]:
        if row.get("date")==ymd:
            if row.get("exception_type")=="1": active.add(row["service_id"])
            elif row.get("exception_type")=="2": active.discard(row["service_id"])
    return active
def next_weekday(d):
    while d.weekday()>=5: d += datetime.timedelta(days=1)
    return d
def stop_matches(name):
    n = norm(name); return all(tok in n for tok in norm(STOP_NAME).split())
def compute_times(tables):
    ref = next_weekday(datetime.date.today()); services = active_services(tables, ref)
    route_ids = None
    if LINE:
        route_ids = {r["route_id"] for r in tables["routes"] if norm(r.get("route_short_name",""))==norm(LINE)}
    stop_ids = {s["stop_id"] for s in tables["stops"] if stop_matches(s.get("stop_name",""))}
    def ok(t):
        if t.get("service_id") not in services: return False
        if route_ids is not None and t.get("route_id") not in route_ids: return False
        return norm(HEADSIGN) in norm(t.get("trip_headsign",""))
    trip_ids = {t["trip_id"] for t in tables["trips"] if ok(t)}
    lo, hi = mins(WIN_START), mins(WIN_END); out = set()
    for st in tables["stop_times"]:
        if st.get("trip_id") in trip_ids and st.get("stop_id") in stop_ids:
            dep = st.get("departure_time") or st.get("arrival_time")
            if dep and lo <= mins(dep) <= hi:
                h, m = dep.split(":")[:2]; out.add(f"{int(h):02d}:{int(m):02d}")
    return sorted(out), ref.isoformat()

# ---------- PDF temporário ----------
def pdf_weekday_times(pdf_bytes):
    """Lê um PDF de horários; se for de DIAS ÚTEIS, devolve a lista de horas da
    paragem/sentido/linha na janela. Devolve (None, motivo) se não der."""
    try:
        import pymupdf as fitz
    except Exception:
        return None, "PyMuPDF não instalado"
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as e:
        return None, f"PDF ilegível: {e}"
    full = " ".join(doc[i].get_text() for i in range(doc.page_count))
    if "Dias Úteis" not in full and "Dias Uteis" not in norm(full).title():
        if "dias uteis" not in norm(full):
            return None, "não é de dias úteis"
    # página da linha+sentido (casa "sentido <destino>" com espaços colapsados)
    target_pg = None
    for i in range(doc.page_count):
        head = re.sub(r'\s+', ' ', norm(doc[i].get_text()[:230]))
        if f"sentido {norm(HEADSIGN)}" in head and (not LINE or norm(LINE) in head.split()):
            target_pg = doc[i]; break
    if target_pg is None:
        return None, "não encontrei a página da linha/sentido"
    words = target_pg.get_text("words")
    # colunas de horas
    time_x = sorted(round(w[0]) for w in words if re.fullmatch(r'\d{1,2}:\d{2}', w[4]))
    if not time_x: return None, "sem horas na página"
    cols = []
    for x in time_x:
        if not cols or x-cols[-1][-1] > 8: cols.append([x])
        else: cols[-1].append(x)
    centers = [sum(c)//len(c) for c in cols]
    def header_for(cx):
        toks = sorted((w[1], w[4]) for w in words if w[1] < 155 and abs(w[0]-cx) <= 6
                      and not re.fullmatch(r'\d{1,2}:\d{2}', w[4]))
        return " ".join(t for _, t in toks)
    toks_needed = norm(STOP_NAME).split()
    target_x = next((cx for cx in centers if all(tok in norm(header_for(cx)) for tok in toks_needed)), None)
    if target_x is None: return None, "não encontrei a coluna da paragem"
    col = sorted((w[1], w[4]) for w in words if re.fullmatch(r'\d{1,2}:\d{2}', w[4]) and abs(w[0]-target_x) <= 6)
    lo, hi = mins(WIN_START), mins(WIN_END)
    out = sorted({f"{int(t.split(':')[0]):02d}:{int(t.split(':')[1]):02d}" for _, t in col if lo <= mins(t) <= hi})
    if not out: return None, "sem horas na janela"
    return out, "ok"

def send_email(subject, body):
    host = os.environ.get("SMTP_HOST","smtp.gmail.com"); port = int(os.environ.get("SMTP_PORT","587"))
    user = os.environ.get("SMTP_USER"); pw = os.environ.get("SMTP_PASS")
    to = os.environ.get("MAIL_TO", user); frm = os.environ.get("MAIL_FROM", user)
    if not (user and pw and to):
        print("[SEM SMTP — email que seria enviado:]\nASSUNTO:", subject, "\n"+body); return
    msg = EmailMessage(); msg["Subject"],msg["From"],msg["To"] = subject,frm,to; msg.set_content(body)
    with smtplib.SMTP(host, port, timeout=60) as s:
        s.starttls(); s.login(user, pw); s.send_message(msg)
    print("Email enviado para", to)

def basename(u): return u.rstrip("/").split("/")[-1].lower()

def date_range_from_name(u):
    """Extrai o intervalo de validade do nome do PDF.
    'horarios_dias_uteis_30_11_a_04_12_2026.pdf' -> (30/11/2026, 04/12/2026)
    'horarios_sabado_28_11_2026.pdf'             -> (28/11/2026, 28/11/2026)"""
    name = basename(u)
    m = re.search(r'(\d{1,2})_(\d{1,2})_a_(\d{1,2})_(\d{1,2})_(\d{4})', name)
    if m:
        d1, mo1, d2, mo2, y = map(int, m.groups())
        try:
            s = datetime.date(y, mo1, d1); e = datetime.date(y, mo2, d2)
            if e < s: e = datetime.date(y + 1, mo2, d2)   # intervalo cruza o ano
            return s, e
        except ValueError: return None
    m = re.search(r'(\d{1,2})_(\d{1,2})_(\d{4})', name)
    if m:
        d, mo, y = map(int, m.groups())
        try: dd = datetime.date(y, mo, d); return dd, dd
        except ValueError: return None
    return None

def main():
    miss = [k for k,v in {"METRO_STOP":STOP_NAME,"METRO_HEADSIGN":HEADSIGN}.items() if not v]
    if miss: sys.exit("Faltam secrets obrigatórios: " + ", ".join(miss))
    old = {}
    if os.path.exists(STATE_FILE):
        try: old = json.load(open(STATE_FILE, encoding="utf-8"))
        except Exception: old = {}
    old_times, old_pages = old.get("times"), old.get("page_files")

    # GTFS
    gurl = GTFS_URL or discover_gtfs_url(PAGE_URL)
    times, ref = compute_times(load_gtfs(fetch(gurl)))
    gtfs_first = old_times is None
    gtfs_changed = (old_times is not None) and (times != old_times)
    print("GTFS:", times, "| first:", gtfs_first, "| changed:", gtfs_changed)

    # Página
    page_ok = True
    try:
        page_files = fetch_pdf_links(WATCH_URL)
        if not page_files: raise RuntimeError("sem PDFs")
    except Exception as e:
        print("Aviso: página vigiada falhou:", e); page_files = old_pages or []; page_ok = False
    page_changed = page_ok and (old_pages is not None) and (set(page_files) != set(old_pages))
    new_files = [f for f in page_files if old_pages is not None and f not in old_pages] if page_ok else []
    new_tt = [f for f in new_files if "horario" in basename(f)]
    print("Página PDFs:", len(page_files), "| novos horários:", [basename(f) for f in new_tt])

    line_txt = f"linha {LINE}" if LINE else "todas as linhas"
    label = f"{STOP_NAME} → {HEADSIGN} ({line_txt})"

    new_other = [f for f in new_files if "horario" not in basename(f)]  # novos PDFs não-horário

    # Processa PDFs temporários novos (só se o GTFS não mandou já)
    temp_hit = None   # (url, times, label_datas)  weekday com horas extraídas
    temp_fail = []    # urls weekday que não consegui ler
    today = datetime.date.today()
    if new_tt and not gtfs_changed and not gtfs_first:
        for u in sorted(new_tt):
            try: data = fetch(u)
            except Exception as e: print("download falhou", basename(u), e); temp_fail.append(u); continue
            res, why = pdf_weekday_times(data)
            print(f"  {basename(u)} -> {why}" + (f" {res}" if res else ""))
            if res:
                rng = date_range_from_name(u)
                if rng and rng[1] < today:
                    print("  (intervalo já passou — ignorado)"); continue
                if rng and rng[0] <= today <= rng[1]:
                    lbl = f"válido esta semana ({rng[0]:%d/%m} a {rng[1]:%d/%m})"
                elif rng and today < rng[0]:
                    lbl = f"válido de {rng[0]:%d/%m} a {rng[1]:%d/%m/%Y}"
                else:
                    lbl = "válido esta semana"
                temp_hit = (u, res, lbl); break
            if why != "não é de dias úteis": temp_fail.append(u)

    # ---- UM email, GTFS prioritário ----
    if gtfs_first:
        send_email(f"🚇 Monitor do metro ativo — {STOP_NAME}",
            f"Monitorização de {label}.\n\nHorários atuais (janela {WIN_START}–{WIN_END}, dias úteis):\n  "
            + ", ".join(times) + "\n\nAvisado quando mudarem, e também se sair um horário temporário de obras.")
    elif gtfs_changed:
        rem=[t for t in old_times if t not in times]; add=[t for t in times if t not in old_times]
        send_email(f"🚇 O horário do teu metro MUDOU — {STOP_NAME}",
            f"{label}\n\nAntes: {', '.join(old_times)}\nAgora: {', '.join(times)}\n\n"
            + (f"Saíram: {', '.join(rem)}\n" if rem else "") + (f"Novos:  {', '.join(add)}\n" if add else "")
            + f"\n(janela {WIN_START}–{WIN_END}, dias úteis)")
    elif temp_hit:
        u, tt, lbl = temp_hit
        send_email(f"🚇 Horário TEMPORÁRIO — {STOP_NAME} ({lbl})",
            f"O Metro publicou um horário temporário de dias úteis (provavelmente obras), {lbl}.\n\n"
            f"{label}, janela {WIN_START}–{WIN_END}:\n"
            f"  Temporário: {', '.join(tt)}\n"
            f"  Normal (GTFS): {', '.join(times)}\n\n"
            f"Fonte: {u}\n\nNo fim do período, volta ao horário normal automaticamente.")
    elif temp_fail:
        send_email("🚇 Novo horário temporário publicado — verifica",
            "Saiu um PDF de horário novo que não consegui ler automaticamente. Confirma se te afeta:\n"
            + "\n".join("  " + u for u in temp_fail))
    elif new_other:
        send_email("🚇 A página de horários do Metro mudou — verifica",
            "Apareceu um ficheiro novo em:\n  " + WATCH_URL + "\n\n"
            + "\n".join("  " + u for u in new_other) + "\n\nVê se te afeta.")
    else:
        print("Sem alterações relevantes.")

    # --- Gravar estado só quando há mudança real, com heartbeat periódico ---
    meaningful = (gtfs_first or old_times is None or times != old_times
                  or (page_ok and old_pages is None)
                  or (page_ok and old_pages is not None and set(page_files) != set(old_pages)))
    HEARTBEAT_DAYS = int(os.environ.get("METRO_HEARTBEAT_DAYS", "20"))
    hb_old = old.get("heartbeat")
    hb_due = True
    if hb_old:
        try: hb_due = (today - datetime.date.fromisoformat(hb_old)).days >= HEARTBEAT_DAYS
        except Exception: hb_due = True
    if meaningful or hb_due:
        out = dict(old); out.update({"stop":STOP_NAME,"headsign":HEADSIGN,"line":LINE,"times":times,"ref":ref,
            "heartbeat": today.isoformat(),
            "updated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
        if page_ok: out["page_files"] = page_files
        elif old_pages is not None: out["page_files"] = old_pages
        json.dump(out, open(STATE_FILE,"w",encoding="utf-8"), ensure_ascii=False, indent=2)
        print("Estado gravado." + (" (heartbeat)" if hb_due and not meaningful else ""))
    else:
        print("Nada a gravar (sem mudanças; heartbeat não devido).")

if __name__ == "__main__":
    main()
