"""Casos T1 locales de solo lectura.

  python tools/md_t1_runner.py run <id> [--target dev|md]
  python tools/md_t1_runner.py diagnose <id> [--target dev|md]

run valida el caso. diagnose añade metadatos técnicos saneados.
Destino predeterminado: dev. E_NOINIT indica que falta configuración o hay
configuración heredada. Inicializa antes el destino abriendo MD Dev o MD.
E_STRUCTURE indica una tabla, paginación o cabecera ausente o incoherente.
En diagnose, range contiene inicio, fin y total. missing_headers usa índices desde cero.
excluded_by_reason agrupa índices de filas visibles desde cero. colspan indica
que el número de celdas o su anchura total no coincide con la tabla.
wo_status_date (caso autorizado en cases.json, con "ot" opcional; sin ella usa la primera
fila del listado) abre la OT y describe el campo mx74-tb sin valores: nº de elementos, qué
atributos (dojovalue, title, prekeyvalue, value) existen y no están vacíos, su longitud y forma
(9 = dígito, X = letra), si read_status_change_time obtuvo una fecha (parsed) y su antigüedad
(lt_1h, lt_24h, lt_7d, gt_7d, future) y offset_hours: horas enteras entre el instante de dojovalue
y el texto de value leído como hora local de este equipo (0 = misma zona; n/a si no se puede).
El comando puede tardar hasta unos 190 s. Usar un timeout de al menos 200 s
o ejecutarlo en segundo plano.
"""
from collections import Counter
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import json
import logging
import multiprocessing
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time


TIMEOUT_SECONDS = 180
LIMIT = 20_000
BUILTINS = ("login", "open_workorders", "list_structure", "list_pagination", "detail_first_row")
SCENARIOS = (*BUILTINS, "wo_status_match", "wo_status_date")
STAGES = ("case", "driver", "cleanup", *SCENARIOS)
CODES = ("OK", "E_NOCASE", "E_NOINIT", "E_NOCRED", "E_AUTH", "E_LOGIN", "E_NET", "E_TIMEOUT",
         "E_MISMATCH", "E_STRUCTURE", "E_UNKNOWN")
SELECTORS = {"login": ("username", "password"), "open_workorders": ("mx38-lb4", "quicksearch"),
             "list_structure": ("mx38-lb4", "tr.tablerow", "next", "previous"),
             "list_pagination": ("mx38-lb4", "tr.tablerow", "next", "previous"),
             "detail_first_row": ("mx45-tb", "mx73-tb"), "wo_status_match": ("mx45-tb", "mx73-tb"),
             "wo_status_date": ("mx45-tb", "mx74-tb")}
UI_IDS = {s for group in SELECTORS.values() for s in group}
HEADERS = {"ot": "OT", "orden de trabajo": "Orden de trabajo", "estado": "Estado", "status": "Estado",
           "descripcion": "Descripción", "cliente": "Cliente", "planta": "Planta", "fecha": "Fecha",
           "tipo de trabajo": "Tipo de trabajo", "seguimiento": "Seguimiento", "no de serie": "Nº de serie"}
IDENTIFIER = re.compile(r"[A-Za-z0-9_.:#-]{1,64}")
SEARCH_KEY = re.compile(r"[a-zA-Z0-9_-]{1,64}")
FILTER_ID = re.compile(r"mx38[-_]tfrow(?:[-_]\d+)?")
# Solo tokens técnicos de la tabla, sin palabras libres aunque sean cortas.
ROW_SHAPE = re.compile(
    r"mx38(?:[-_](?:tbod|tdrow|tfrow|row))*(?:[-_](?:lb|tb|c|r))?"
    r"(?:[-_](?:n|[cr]?\[[RC]:n\]))+"
)
EXCLUSIONS = ("filter", "single_cell", "colspan")
STATUS_DATE_ATTRIBUTES = ("dojovalue", "title", "prekeyvalue", "value")
AGES = ("lt_1h", "lt_24h", "lt_7d", "gt_7d", "future")
# Solo la forma: dígitos como 9, letras como X; separadores de fecha tal cual, el resto como ?.
DATE_SHAPE = re.compile(r"[9X/:.,+\- ?]{1,32}")
ROW_CLASSES = {"tablerow", "tableroweven", "tablerowodd", "odd", "even", "selected",
               "tablehead", "tableheader", "tfrow", "filterrow", "tablefilter", "summary", "total"}


class TableStructureError(Exception):
    """La estructura no permite comprobar la lista de forma inequívoca."""


def emit(report, *, case_id=None, diagnose=True):
    """Única salida, también para el búfer entre procesos. Nunca serializar el DOM."""
    numbers = {"ms", "line", "count", "tabs", "frames", "rows", "columns", "empty_rows",
               "first", "last", "total_rows", "page", "pages", "length", "range_candidates",
               "visible_rows", "excluded_rows", "rows_without_id", "header_rows", "header_cells",
               "th_count", "headers_unknown", "classes_unknown", "anchors", "elements"}
    flags = {"found", "visible", "clickable", "changed", "next", "previous", "empty", "matches", "present", "parsed"}
    choices = {
        "stage": STAGES, "code": CODES, "verdict": ("pass", "fail", "error"),
        "result": ("pass", "fail", "error"), "selector": UI_IDS, "id": UI_IDS,
        "reason": ("no_anchor", "many_anchors", "no_container"),
        "tag": ("input", "a", "button", "span", "div", "table", "tr", "td", "img"),
        "class": ("tablerow", "text", "fld", "textbox", "table", "textinput", "link"),
        "ready": ("loading", "interactive", "complete"),
        "path": ("/", "/maximo", "/maximo/", "/maximo/ui", "/maximo/webclient/login/login.jsp"),
        "field": ("ot", "list_status", "detail_status"), "kind": ("empty", "digits", "letters", "mixed"),
        "name": STATUS_DATE_ATTRIBUTES, "age": AGES,
        "exception": ("Exception", "TableStructureError", "RuntimeError", "ValueError", "TypeError", "KeyError", "OSError",
                      "AttributeError", "IndexError", "PermissionError", "FileNotFoundError", "JSONDecodeError",
                      "MaximoCredentialsError", "CredentialStoreError", "MaximoAccessBlockedError",
                      "MaximoNetworkError", "MaximoServiceError", "MaximoLoginError", "TimeoutException",
                      "WebDriverException", "StaleElementReferenceException", "NoSuchElementException",
                      "SessionNotCreatedException", "EdgeHeadlessStartError", "ElementClickInterceptedException"),
    }

    allowed = {
        "root": {"stage", "ms", "code", "verdict", "steps", "fields", "tables", "exception", "trace", "status_date"},
        "steps": {"stage", "ms", "result", "selectors", "ready", "path", "tabs", "frames", "changed"},
        "selectors": {"selector", "found", "count", "visible", "clickable", "tag", "id", "class"},
        "tables": {"headers", "rows", "columns", "empty_rows", "first", "last", "total_rows",
                   "page", "pages", "next", "previous", "range", "range_candidates", "visible_rows",
                   "excluded_rows", "rows_without_id", "id_shapes", "first_classes", "last_classes",
                   "cell_counts", "header_rows", "header_cells", "th_count", "headers_unknown", "missing_headers",
                   "excluded_by_reason", "classes_unknown", "anchors", "reason", "snapshot_cells"},
        "fields": {"field", "length", "kind", "matches", "empty"},
        "status_date": {"elements", "attributes", "parsed", "age", "offset_hours"},
        "attributes": {"name", "present", "empty", "length", "shape"},
        "trace": {"file", "line", "function"},
    }

    def clean(data, section="root"):
        safe = {}
        for key, value in data.items():
            if key not in allowed[section]:
                continue
            if key in numbers and type(value) is int and 0 <= value < 10**10:
                safe[key] = value
            elif key in flags and type(value) is bool:
                safe[key] = value
            elif key in choices and type(value) is str and value in choices[key]:
                safe[key] = value
            elif key == "shape" and type(value) is str and DATE_SHAPE.fullmatch(value):
                safe[key] = value
            elif key == "offset_hours" and (value == "n/a" or (type(value) is int and -48 <= value <= 48)):
                safe[key] = value
            elif key == "status_date" and type(value) is dict:
                safe[key] = clean(value, "status_date")
            elif key == "file" and type(value) is str and re.fullmatch(r"[a-zA-Z_]\w{0,60}\.py", value, re.ASCII):
                safe[key] = value
            elif key == "function" and type(value) is str and IDENTIFIER.fullmatch(value) and value.isidentifier():
                safe[key] = value
            elif key == "headers" and type(value) is list:
                safe[key] = [h for h in value[:64] if type(h) is str and h in HEADERS.values()]
            elif key in ("first_classes", "last_classes") and type(value) is list:
                safe[key] = [c for c in value[:16] if type(c) is str and c in ROW_CLASSES]
            elif key == "range" and type(value) is list:
                safe[key] = value if len(value) == 3 and all(type(n) is int and 0 <= n < 10**10 for n in value) else []
            elif key == "missing_headers" and type(value) is list:
                safe[key] = [i for i in value[:256] if type(i) is int and 0 <= i < 10_000]
            elif key == "excluded_by_reason" and type(value) is dict:
                safe[key] = {reason: [i for i in indices[:64] if type(i) is int and 0 <= i < 10_000]
                             for reason, indices in value.items() if reason in EXCLUSIONS and type(indices) is list}
            elif key in ("id_shapes", "cell_counts", "snapshot_cells") and type(value) is dict:
                safe[key] = {}
                for label, count in value.items():
                    if type(label) is not str or type(count) is not int or not 0 < count < 10**10:
                        continue
                    if key == "id_shapes":
                        if label != "other" and not _valid_shape(label):
                            continue
                        if len(safe[key]) - int("other" in safe[key]) >= 8:
                            label = "other"
                        safe[key][label] = safe[key].get(label, 0) + count
                    elif re.fullmatch(r"[0-9]{1,4}", label):
                        safe[key][label] = count
            elif key in allowed and type(value) is list:
                safe[key] = [clean(item, key) for item in value[:3 if key == "trace" else 16] if type(item) is dict]
        return safe

    safe = clean(report)
    if case_id is not None:
        safe["case"] = case_id if SEARCH_KEY.fullmatch(case_id) else ""
    if not diagnose:
        safe = {k: v for k, v in safe.items() if k in ("case", "stage", "ms", "verdict", "code")}
    for key in ("steps", "tables", "fields", "status_date", "trace", "exception", None):
        line = json.dumps(safe, separators=(",", ":"))
        if len(line) <= LIMIT:
            return line
        safe.pop(key, None)
    return '{"code":"E_UNKNOWN","verdict":"error","stage":"case","ms":0}'


def _arguments(args):
    # No devolver argumentos libres ni dejar que argparse los copie a stderr.
    if len(args) not in (2, 4) or args[0] not in ("run", "diagnose"):
        return "", None
    if len(args) == 4 and (args[2] != "--target" or args[3] not in ("dev", "md")):
        return "", None
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{0,63}", args[1]):
        return "", None
    return args[1], args[3] if len(args) == 4 else "dev"


def _case(case_id):
    if case_id in BUILTINS:
        return {"scenario": case_id}
    root = Path(os.environ.get("LOCALAPPDATA", ""))
    if not root.is_absolute():
        return None
    try:
        cases = json.loads((root / "MaximoDesktop-t1" / "cases.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    case = cases.get(case_id) if isinstance(cases, dict) else None
    if not isinstance(case, dict) or case.get("authorized") is not True:
        return None
    if case.get("scenario") not in SCENARIOS:
        return None
    if case["scenario"] == "wo_status_match":
        # Selenium interpreta controles y códigos privados como teclas.
        if not isinstance(case.get("ot"), str) or not SEARCH_KEY.fullmatch(case["ot"]):
            return None
        if not isinstance(case.get("expected_status"), str) or not case["expected_status"].strip():
            return None
        return {key: case[key] for key in ("scenario", "ot", "expected_status")}
    if case["scenario"] == "wo_status_date":
        # Sin "ot" se usa la primera fila del listado, como detail_first_row.
        if "ot" in case:
            if not isinstance(case["ot"], str) or not SEARCH_KEY.fullmatch(case["ot"]):
                return None
            return {"scenario": "wo_status_date", "ot": case["ot"]}
    return {"scenario": case["scenario"]}


def _error(report, error):
    # No formatear el traceback: incluiría líneas de código y el mensaje.
    root = Path(__file__).resolve().parents[1]
    trace = []
    tb = error.__traceback__
    while tb:
        code = tb.tb_frame.f_code
        source = Path(code.co_filename)
        if source.is_absolute() and source.parent in (root, root / "tools"):
            trace.append(dict(file=source.name, line=tb.tb_lineno, function=code.co_name))
        tb = tb.tb_next
    report.update(exception=type(error).__name__, trace=trace[-3:])


def _error_code(error):
    import maximo_client as md
    from app_paths import CREDENTIAL_PATH
    from credential_store import CredentialStoreError
    from login_guard import MaximoAccessBlockedError, MaximoNetworkError, MaximoServiceError

    if isinstance(error, TableStructureError):
        return "E_STRUCTURE"
    if isinstance(error, md.MaximoCredentialsError):
        # MD usa la misma excepción para ausencia y rechazo.
        return "E_AUTH" if CREDENTIAL_PATH.exists() else "E_NOCRED"
    if isinstance(error, CredentialStoreError):
        return "E_NOCRED"
    if isinstance(error, MaximoAccessBlockedError):
        return "E_AUTH"
    if isinstance(error, md.MaximoLoginError):
        return "E_LOGIN"
    if isinstance(error, md.TimeoutException):
        return "E_TIMEOUT"
    if (type(error) is RuntimeError and error.args and isinstance(error.args[0], str)
            and error.args[0].startswith("Tiempo agotado")):
        return "E_TIMEOUT"
    if isinstance(error, (MaximoNetworkError, MaximoServiceError)):
        return "E_NET"
    if isinstance(error, md.WebDriverException) and md.network_error(error) is not None:
        return "E_NET"
    return "E_UNKNOWN"


def _inspect(driver, step, previous):
    # Instantánea posterior a la etapa, incluso si una espera de MD falló.
    state = driver.execute_script("""
        return {ready:document.readyState, path:location.pathname, frames:window.frames.length,
          selectors:arguments[0].map(selector=>{
            const css={'tr.tablerow':'tr.tablerow[id^="mx38"]',
              next:'a[id^="mx38"][title^="Página siguiente"]',
              previous:'a[id^="mx38"][title^="Página anterior"]'};
            const nodes=document.querySelectorAll(css[selector] || '[id="'+selector+'"]'), e=nodes[0];
            const visible=!!e && !!e.getClientRects().length && getComputedStyle(e).visibility!=='hidden';
            return {selector,count:nodes.length,found:!!e,visible,
              clickable:visible && !e.disabled && e.getAttribute('aria-disabled')!=='true',
              tag:e?.localName,id:e?.id,class:e?.classList[0]};
          })};
    """, list(SELECTORS.get(step["stage"], ())))
    for key in ("ready", "path", "frames", "selectors"):
        step[key] = state.get(key)
    step["tabs"] = len(driver.window_handles)
    if previous:
        step["changed"] = any(step.get(k) != previous.get(k) for k in ("path", "tabs", "frames"))


def _shape(report, field, value):
    from deep_links import OT_URI_PATTERN
    kind = "empty" if not value else "digits" if value.isdigit() else "letters" if value.isalpha() else "mixed"
    report.setdefault("fields", []).append(dict(
        field=field, empty=not value, length=len(value), kind=kind,
        matches=bool(OT_URI_PATTERN.fullmatch(value)) if field == "ot" else bool(value.strip())))


def _value_shape(value):
    """Forma sin contenido: 9 por dígito, X por letra, espacio, separadores de fecha o ?."""
    shape = "".join("9" if c.isdigit() else "X" if c.isalpha() else c if c in "/:.,+- " else "?"
                    for c in str(value)[:32])
    return shape if DATE_SHAPE.fullmatch(shape) else "?"


def _age(iso):
    from datetime import datetime, timezone
    try:
        seconds = (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds()
    except (TypeError, ValueError):
        return None
    return ("future" if seconds < -60 else "lt_1h" if seconds < 3600 else "lt_24h" if seconds < 86400
            else "lt_7d" if seconds < 7 * 86400 else "gt_7d")


_STATUS_DATE = r"""
    return [...document.querySelectorAll('[id="mx74-tb"]')].slice(0,8).map(e=>
      Object.fromEntries(arguments[0].map(n=>{
        const v=e[n]!==undefined && e[n]!==null ? e[n] : e.getAttribute(n);
        return [n, v===null||v===undefined ? null : String(v)];
      })));
"""


def _offset_hours(md, element):
    """Horas enteras entre el instante de dojovalue y el texto de value leído como hora local del equipo.

    0 indica que Maximo muestra la hora de este equipo; otro valor, que la zona del servidor difiere.
    'n/a' si falta alguno de los dos o no se pueden interpretar. Solo un número, nunca valores."""
    from datetime import datetime
    try:
        absolute = md.parse_status_change_time({"dojovalue": element.get("dojovalue")})
        shown = md.parse_status_change_time({"value": element.get("value")})
        if not absolute or not shown:
            return "n/a"
        seconds = (datetime.fromisoformat(shown) - datetime.fromisoformat(absolute)).total_seconds()
        hours = round(seconds / 3600)
        return hours if -48 <= hours <= 48 else "n/a"
    except (TypeError, ValueError, AttributeError):
        return "n/a"


def _status_date(driver, md):
    """Metadatos del campo mx74-tb: nunca valores. Solo existencia, longitud, forma y antigüedad."""
    elements = driver.execute_script(_STATUS_DATE, list(STATUS_DATE_ATTRIBUTES)) or []
    first = elements[0] if elements else {}
    attributes = []
    for name in STATUS_DATE_ATTRIBUTES:
        value = first.get(name)
        item = dict(name=name, present=value is not None, empty=not (value or "").strip())
        if value:
            item.update(length=len(value), shape=_value_shape(value))
        attributes.append(item)
    iso = md.read_status_change_time(driver)
    result = dict(elements=len(elements), attributes=attributes, parsed=bool(iso),
                  offset_hours=_offset_hours(md, first))
    if iso and _age(iso):
        result["age"] = _age(iso)
    return result


# MD solo exporta la lista principal como XLS. Completar la lectura de filas
# visibles con las cabeceras y los controles de la lista mx38, sin descargar.
_TABLE = r"""
    const visible=e=>e.getClientRects().length && getComputedStyle(e).visibility!=='hidden';
    const anchors=[...document.querySelectorAll('[id="mx38-lb4"]')].filter(visible);
    if(anchors.length!==1) return {anchors:anchors.length,reason:anchors.length?'many_anchors':'no_anchor'};
    const anchor=anchors[0];
    let root=anchor?.parentElement;
    while(root && !root.querySelector('tr.tablerow[id^="mx38"],th,[role=columnheader],tr.tablehead,tr.tableheader'))
      root=root.parentElement;
    if(!root || root===document.body || root===document.documentElement) return {anchors:1,reason:'no_container'};
    const heads=[...root.querySelectorAll('tr')].filter(r=>visible(r) &&
      (r.matches('.tablehead,.tableheader') || r.querySelector(':scope > th,:scope > [role=columnheader]')));
    const headers=heads.length===1 ? [...heads[0].cells].map(c=>c.innerText.trim()) : [];
    const ranges=[...root.querySelectorAll('label')].filter(visible)
      .map(e=>e.innerText.trim().match(/^(\d+)\s*-\s*(\d+)\s+de\s+(\d+)$/)).filter(Boolean);
    const control=(name,icon)=>{
      const links=[...root.querySelectorAll('a[title^="Página '+name+'"]')].filter(visible);
      const a=links[0];
      if(links.length!==1 || !/^mx38[-_]/.test(a.id) || a.getAttribute('aria-disabled')==='true' ||
         !a.querySelector('img[src*="'+icon+'_on"]')) return null;
      return a;
    };
    const visibleRows=[...root.querySelectorAll('tr.tablerow')].filter(visible);
    const scope=[...document.querySelectorAll('tr.tablerow')].filter(r=>visible(r) && /^mx38[-_]/.test(r.id));
    // Solo estructura. No devolver valores de celdas ni inferir el tipo por su contenido.
    const width=r=>[...r.cells].reduce((n,c)=>n+c.colSpan,0);
    const rows=visibleRows.map(r=>({id:r.id,classes:[...r.classList],cells:r.cells.length,span:width(r),
      empty:[...r.cells].every(c=>c.matches(':empty')),
      filter:!!r.querySelector('input[id^="mx38_tfrow_"]')}));
    // Misma selección que worklog_snapshot, sin leer valores para contar celdas.
    return {anchors:anchors.length, headers, rows, snapshot_sizes:scope.map(r=>r.querySelectorAll('td').length),
      header_width:heads.length===1 ? width(heads[0]) : 0,
      scope_matches:scope.length===rows.length && scope.every((r,i)=>r===visibleRows[i]),
      header_rows:heads.length, header_cells:heads.reduce((n,r)=>n+r.cells.length,0),
      th_count:heads.reduce((n,r)=>n+[...r.cells].filter(c=>c.localName==='th').length,0),
      range_candidates:ranges.length, range:ranges.length===1 ? ranges[0].slice(1).map(Number) : [],
      next:control('siguiente','next'),previous:!!control('anterior','previous')};
"""


def _valid_shape(shape):
    return len(shape) <= 32 and ROW_SHAPE.fullmatch(shape) is not None


def _row_shape(identifier):
    # Los ids de fila de Maximo son estructurales. Si falta un índice que
    # enmascarar o la forma no es técnica, nunca devolver el id original.
    shape = identifier[:4] + re.sub(r"[0-9]+", "n", identifier[4:])
    return shape if shape != identifier and _valid_shape(shape) else "other"


def _table_structure(info, headers, page):
    visible = info["rows"]
    shapes = [_row_shape(row["id"]) for row in visible]
    filters = {i for i, row in enumerate(visible) if row["filter"] or FILTER_ID.fullmatch(row["id"])}
    columns = max((row["cells"] for i, row in enumerate(visible) if i not in filters), default=0)
    width = info["header_width"] or columns
    rows, excluded = [], {}
    for i, row in enumerate(visible):
        if i in filters:
            reason = "filter"
        elif row["cells"] == 1 and width != 1:
            reason = "single_cell"
        elif row["cells"] != width or row["span"] != width:
            reason = "colspan"
        else:
            rows.append(row)
            continue
        excluded.setdefault(reason, []).append(i)
    missing = [i for i in range(columns) if i >= len(headers) or headers[i] is None]
    table = dict(
        page=page, anchors=info["anchors"], range=info["range"], range_candidates=info["range_candidates"],
        next=bool(info["next"]), previous=bool(info["previous"]),
        headers=headers, header_rows=info["header_rows"], header_cells=info["header_cells"],
        th_count=info["th_count"], headers_unknown=info["header_cells"] - sum(bool(h) for h in headers),
        missing_headers=missing, rows=len(rows), visible_rows=len(visible), excluded_rows=len(visible) - len(rows),
        excluded_by_reason=excluded, classes_unknown=sum(c not in ROW_CLASSES for row in visible for c in row["classes"]),
        columns=columns, rows_without_id=sum(not row["id"] for row in visible), empty_rows=sum(row["empty"] for row in visible),
        id_shapes=dict(Counter(shapes)), cell_counts=dict(Counter(str(row["cells"]) for row in visible)),
        snapshot_cells=dict(Counter(map(str, info["snapshot_sizes"]))),
        first_classes=visible[0]["classes"] if visible else [], last_classes=visible[-1]["classes"] if visible else [],
    )
    return table, rows


def _list(driver, scenario, report):
    import maximo_client as md
    from technician_sat import TechnicianSatPreparer
    from workorder_start import normalized

    # Solo los métodos de lectura de la página actual. No abrir pestañas SAT.
    reader = TechnicianSatPreparer(driver, "")
    limit = 3 if scenario == "list_pagination" else 1
    page_size = None
    expected_first = 1
    for page in range(1, limit + 1):
        reader.idle()
        if reader.dialogs():
            raise RuntimeError()
        info = driver.execute_script(_TABLE)
        if info.get("reason"):
            report.setdefault("tables", []).append(dict(page=page, anchors=info["anchors"], reason=info["reason"]))
            raise TableStructureError()
        headers = [HEADERS.get(normalized(h)) for h in info["headers"]]
        table, rows = _table_structure(info, headers, page)
        report.setdefault("tables", []).append(table)
        ids = [row["id"] for row in info["rows"]]
        if info["range_candidates"] != 1 or len(info["range"]) != 3:
            raise TableStructureError()
        first, last, total = info["range"]
        table.update(first=first, last=last, total_rows=total)
        if (not info["scope_matches"] or len(set(ids)) != len(ids) or table["rows_without_id"]
                or not table["columns"] or first != expected_first or not first <= last <= total
                or last - first + 1 != len(rows)):
            raise TableStructureError()
        page_size = page_size or len(rows)
        table["pages"] = (total + page_size - 1) // page_size
        expected_first = last + 1
        if scenario == "detail_first_row":
            # Las cabeceras desconocidas conservan su posición como None.
            # Solo OT y Estado deben estar reconocidas y ser únicas.
            ot_columns = [i for i, h in enumerate(headers) if h in ("OT", "Orden de trabajo")]
            if (table["header_rows"] != 1 or table["header_cells"] != table["columns"]
                    or len(headers) != table["columns"]
                    or len(headers) != rows[0]["cells"] or len(ot_columns) != 1 or headers.count("Estado") != 1):
                raise TableStructureError()
            snapshot = [r for r in reader.worklog_snapshot()["rows"] if re.match(r"^mx38[-_]", r["id"])]
            table["snapshot_cells"] = dict(Counter(str(len(r["cells"])) for r in snapshot))
            if [r["id"] for r in snapshot] != ids:
                raise TableStructureError()
            cells = next(r["cells"] for r in snapshot if r["id"] == rows[0]["id"])
            if len(cells) != len(headers):
                raise TableStructureError()
            ot, expected = cells[ot_columns[0]], cells[headers.index("Estado")]
            _shape(report, "ot", ot)
            _shape(report, "list_status", expected)
            if not SEARCH_KEY.fullmatch(ot) or not expected.strip():
                raise RuntimeError()
            return ot, expected
        if page == limit:
            break
        if last == total:
            break
        if not info["next"] or not info["next"].is_enabled() or not info["next"].is_displayed():
            raise RuntimeError()
        info["next"].click()
        md.wait_for(driver, lambda d: (d.execute_script(_TABLE) or {}).get("range", [])[:1] == [expected_first],
                    "paginación de OT")
    return None


def _execute(case, profile, report, progress):
    import maximo_client as md
    driver = None
    scenario = case["scenario"]

    @contextmanager
    def step(name):
        report["stage"] = name
        progress()
        started = time.monotonic()
        current = dict(stage=name, result="error")
        try:
            yield
            current["result"] = "fail" if report.get("code") == "E_MISMATCH" else "pass"
        finally:
            current["ms"] = int((time.monotonic() - started) * 1000)
            if "steps" in report:
                if driver is not None:
                    try:
                        _inspect(driver, current, report["steps"][-1] if report["steps"] else None)
                    except Exception:
                        pass  # La observación no debe ocultar el error de la etapa.
                report["steps"].append(current)

    try:
        with step("driver"):
            driver = md.setup_driver(headless=True, profile_dir=profile, download_dir=profile)
        with step("login"):
            md.login(driver)  # También espera a que se cargue la aplicación.
        if scenario != "login":
            with step("open_workorders"):
                md.open_workorders_app(driver)
        by_listing = scenario == "wo_status_date" and "ot" not in case
        if scenario in ("list_structure", "list_pagination", "detail_first_row") or by_listing:
            with step("list_pagination" if scenario == "list_pagination" else "list_structure"):
                target = _list(driver, "detail_first_row" if by_listing else scenario, report)
        elif scenario == "wo_status_match":
            target = case["ot"], case["expected_status"]
        if scenario == "wo_status_date":
            with step(scenario):
                ot = case["ot"] if "ot" in case else target[0]
                if "ot" in case:
                    _shape(report, "ot", ot)
                md.open_information_record(driver, ot)
                report["status_date"] = _status_date(driver, md)
        if scenario in ("detail_first_row", "wo_status_match"):
            with step(scenario):
                ot, expected = target
                if scenario == "wo_status_match":
                    _shape(report, "ot", ot)
                actual = md.read_workorder_status(driver, ot)
                _shape(report, "detail_status", actual)
                if actual != expected:
                    report["code"] = "E_MISMATCH"
        report.setdefault("code", "OK")
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                report["stage"] = "cleanup"
                raise


def _worker(case, profile, diagnose, buffer, ready):
    logging.disable(logging.CRITICAL)
    # No arrancar Edge hasta que el supervisor haya asignado el Job Object.
    if not ready.wait(TIMEOUT_SECONDS):
        return
    report = {"stage": "driver"}
    if diagnose:
        report["steps"] = []

    def publish():
        buffer.value = emit(report, diagnose=diagnose).encode("ascii")

    with open(os.devnull, "w") as sink:
        for fd in (1, 2):
            os.dup2(sink.fileno(), fd)
        try:
            _execute(case, profile, report, publish)
        except BaseException as error:
            _error(report, error)
            report["code"] = _error_code(error)
        publish()


@contextmanager
def _worker_job(process):
    if os.name != "nt":
        yield
        return
    import ctypes
    from ctypes import wintypes as W
    from desktop_edge import DesktopProcess, ExtendedJobLimits

    # DesktopProcess crea su propio escritorio y proceso. Aquí ya tenemos
    # el HANDLE de multiprocessing en process.sentinel (Windows).
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, W.LPCWSTR]
    k.CreateJobObjectW.restype = W.HANDLE
    k.SetInformationJobObject.argtypes = [W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.DWORD]
    k.AssignProcessToJobObject.argtypes = [W.HANDLE, W.HANDLE]
    k.CloseHandle.argtypes = [W.HANDLE]
    job = k.CreateJobObjectW(None, None)
    DesktopProcess._check(job)
    try:
        limits = ExtendedJobLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        DesktopProcess._check(k.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        DesktopProcess._check(k.AssignProcessToJobObject(job, process.sentinel))
        yield
    finally:
        k.CloseHandle(job)


def _stop(process):
    # También cubre un bloqueo en el constructor de Edge o en driver.quit().
    try:
        if os.name == "nt":
            taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
            subprocess.run([taskkill, "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        if process.is_alive():
            process.kill()
        process.join()


def _supervise(case, profile, diagnose, deadline):
    if time.monotonic() >= deadline:
        return dict(stage="driver", code="E_TIMEOUT")
    ctx = multiprocessing.get_context("spawn")
    # Solo metadatos ya saneados en memoria, sin archivos ni argumentos libres.
    buffer = ctx.RawArray("c", LIMIT + 1)
    ready = ctx.Event()
    process = ctx.Process(target=_worker, args=(case, profile, diagnose, buffer, ready))
    process.start()
    try:
        with _worker_job(process):
            ready.set()
            process.join(max(0, deadline - time.monotonic()))
            timed_out = process.is_alive()
    finally:
        if process.is_alive():
            _stop(process)
    try:
        report = json.loads(buffer.value)
    except ValueError:
        report = {"stage": "driver"}
    if timed_out:
        report["code"] = "E_TIMEOUT"
    elif process.exitcode or report.get("code") not in CODES:
        report["code"] = "E_UNKNOWN"
    return report


def _sweep_profiles(directory, cleanup):
    cutoff = time.time() - 3600
    for path in directory.glob("maximo-t1-*"):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISDIR(info.st_mode) and info.st_mtime < cutoff
                and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            cleanup(path)


def _run(case_id, target, diagnose, deadline):
    case = _case(case_id)
    if case is None:
        return dict(stage="case", code="E_NOCASE")
    os.environ["MAXIMO_DESKTOP_DEV"] = "1" if target == "dev" else "0"
    os.environ.pop("MAXIMO_DESKTOP_WAREHOUSE_DEV", None)
    from app_paths import BASE_DIR, CONFIG_PATH, EDGE_PROFILE_DIR

    # Misma ruta que config.LEGACY_CONFIG_PATH, sin importar config ni migrar.
    if not CONFIG_PATH.is_file() or (BASE_DIR / "config.json").exists():
        return dict(stage="case", code="E_NOINIT")
    import maximo_client as md

    _sweep_profiles(EDGE_PROFILE_DIR, md.cleanup_edge_profile)
    profile = md.create_edge_profile("maximo-t1-")
    try:
        report = _supervise(case, profile, diagnose, deadline)
    finally:
        cleaned = md.cleanup_edge_profile(profile)
    if not cleaned:
        report.update(stage="cleanup", code="E_TIMEOUT" if report["code"] == "E_TIMEOUT" else "E_UNKNOWN")
    return report


def main(args, output=None):
    if list(args) == ["--help"]:
        print(__doc__, "Integrados: " + ", ".join(BUILTINS), "Códigos: " + ", ".join(CODES),
              sep="\n", file=output)
        return 0
    start = time.monotonic()
    logging.disable(logging.CRITICAL)
    case_id, target = _arguments(args)
    diagnose = bool(args) and args[0] == "diagnose"
    report = dict(stage="case", code="E_NOCASE")
    if target:
        try:
            with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
                report = _run(case_id, target, diagnose, start + TIMEOUT_SECONDS)
        except BaseException as error:
            report["code"] = "E_UNKNOWN"
            _error(report, error)
    report["verdict"] = {"OK": "pass", "E_MISMATCH": "fail"}.get(report["code"], "error")
    report["ms"] = int((time.monotonic() - start) * 1000)
    # Un argumento desconocido podría ser un dato operativo escrito por error.
    public_id = case_id if report["stage"] != "case" else ""
    print(emit(report, case_id=public_id, diagnose=diagnose), file=output)
    return 0 if report["code"] == "OK" else 1


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    # Reservar el único canal de salida antes de importar MD o extensiones nativas.
    with os.fdopen(os.dup(1), "w", encoding="utf-8") as output, open(os.devnull, "w") as sink:
        for fd in (1, 2):
            os.dup2(sink.fileno(), fd)
        sys.exit(main(sys.argv[1:], output))
