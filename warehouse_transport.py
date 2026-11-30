from task_priorities import AUTOMATIC, HIGH, JobCancelled, coordinator, scheduled
"""Headless warehouse transport with explicit action gates and guarded submissions."""
from dataclasses import replace
import json
import logging
import re
import time
import traceback
from threading import Event
from selenium.common.exceptions import WebDriverException, TimeoutException

from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait

import maximo_client as client
from warehouse import ACTIONS, FINAL_STATES, WarehouseResult, freeze_items, serials_match
from workorder_start import WorkorderStarter, normalized
from warehouse_diagnostics import sanitize, log_exception
from warehouse_recovery import RecoveryStore, recovery_item, PendingOperationError, preparation_retry_allowed, warehouse_retry_allowed

REPAIR_HISTORY = {'technician_discard':'Desechar equipo','technician_close':'Cerrar OT'}
SAT_ACTIONS = {'technician_sat_external': 'SAT Externo', 'receive_sat_external': 'SAT Externo', 'receive_sat_internal': 'SAT Interno'}


def unique_caption(options, caption):
    matches = [o for o in options if normalized(o['caption']) == normalized(caption)]
    if len(matches) != 1 or matches[0].get('disabled'):
        raise RuntimeError(f'No existe una única opción habilitada «{caption}».')
    return matches[0]


class WarehouseSession:
    def diagnostic_context(self):
        """Read bounded UI context only; no HTML, credentials, cookies or URL query."""
        ui = self.driver.execute_script(r"""
            const visible=e=>e.getClientRects().length&&getComputedStyle(e).visibility!=='hidden';
            return {path:location.pathname,title:document.title,
              fields:[...document.querySelectorAll('label[for]')].filter(e=>visible(e)&&
                /^(Orden de trabajo|Estado)[ *:]*$/i.test(e.textContent.trim())).map(l=>({
                  caption:l.textContent.trim(),value:document.getElementById(l.htmlFor)?.value})),
              dialogs:[...document.querySelectorAll('[role=dialog],#warndiv_inner')].filter(visible).slice(0,6).map(d=>({
                id:d.id,text:d.innerText.slice(0,3000),
                radios:[...d.querySelectorAll('input[type=radio]')].map(r=>({id:r.id,checked:r.checked,
                  caption:(r.getAttribute('aria-labelledby')||'').split(/\s+/)
                    .map(id=>document.getElementById(id)?.textContent||'').join(' ')}))}))};
        """)
        caps = self.driver.capabilities
        return {'ui': ui, 'browser': {k: caps.get(k) for k in ('browserName','browserVersion','platformName')},
                'driver_version': caps.get('msedge',{}).get('msedgedriverVersion','').split(' ')[0]}

    def __init__(self):
        self.profile = client.create_edge_profile('maximo-warehouse-')
        self.driver = None
        try:
            self.driver = client.setup_driver(headless=True, profile_dir=self.profile)
            client.login(self.driver, headless=True)
        except Exception:
            self.close()
            raise

    def close(self):
        try:
            if self.driver is not None:
                self.driver.quit()
        finally:
            client.cleanup_edge_profile(self.profile)

    def open(self, ot):
        client.open_workorders_app(self.driver, headless=True)
        status = client.read_workorder_status(self.driver, ot)
        self.reader = WorkorderStarter(self.driver, ot, timeout=45)
        self.reader.idle()
        self.reader.check_ot()
        return status

    def identity(self):
        self.reader.check_ot()
        # Keep label normalization consistent with Python's NFKD, including º/°.
        return self.driver.execute_script(r"""
            const norm=t=>String(t||'').normalize('NFKD').replace(/[\u0300-\u036f]/g,'')
              .replace(/\s+/g,' ').replace(/^[ *:]+|[ *:]+$/g,'').toLowerCase();
            const result={};
            for(const name of ['Activo','Nº de serie','Planta']) {
              const label=[...document.querySelectorAll('label[for]')].find(e=>
                e.getClientRects().length && norm(e.textContent)===norm(name));
              const field=label&&document.getElementById(label.htmlFor);
              result[name]=field?String(field.value||'').trim():null;
            }
            return result;
        """)

    def check(self, state, identity):
        self.reader.idle()
        self.reader.check_ot()
        actual = self.reader.value('Estado')
        if actual != state:
            raise RuntimeError(f'Estado real {actual}; se requiere {state}.')
        if self.identity() != identity:
            raise RuntimeError('La identidad del equipo ha cambiado.')

    def choice(self, caption):
        self.reader.reject_dialogs(('inputwf-dialog_inner',))
        dialogs = self.reader.dialogs()
        if len(dialogs) != 1 or dialogs[0].get_attribute('id') != 'inputwf-dialog_inner':
            raise RuntimeError('Maximo no muestra el diálogo esperado; requiere revisión.')
        data = self.driver.execute_script("""
            return [...arguments[0].querySelectorAll('input[type=radio]')]
              .filter(r=>r.getClientRects().length).map(r=>({id:r.id,disabled:r.disabled,
                checked:r.checked,caption:(r.getAttribute('aria-labelledby')||'').split(/\\s+/)
                  .map(id=>document.getElementById(id)?.textContent||'').join(' ')}));
        """, dialogs[0])
        return unique_caption(data, caption)

    def accept_button(self):
        dialog = self.reader.dialogs()[0]
        buttons = [b for b in dialog.find_elements(By.TAG_NAME, 'button')
                   if b.is_displayed() and b.is_enabled() and normalized(b.text) == 'aceptar']
        if len(buttons) != 1:
            raise RuntimeError('No existe un único botón Aceptar habilitado.')
        return buttons[0]

    def verify(self, ot, expected, identity):
        # A fresh retrieval, not the transient post-click DOM, establishes success.
        self.reader.idle()
        if self.reader.dialog_snapshot():
            raise RuntimeError('Maximo requiere revisión de un diálogo posterior.')
        self.driver.refresh()
        WebDriverWait(self.driver, 45).until(
            lambda d: d.execute_script("return document.readyState==='complete'"))
        self.reader.idle()
        if self.reader.value('Orden de trabajo') != ot:
            self.open(ot)
        self.check(expected, identity)
        return expected

    def external_sat_details(self, text, initial_state, identity, before_accept):
        return self.sat_details('receive_sat_external', text, initial_state, identity, before_accept)

    def sat_details(self, action, text, initial_state, identity, before_accept, *, laboratory='', on_created=None):
        if action == 'receive_sat_internal':
            from warehouse_sat_internal import InternalSatFlow
            flow = InternalSatFlow(self)
            flow.select_laboratory(laboratory, initial_state, identity)
            self.rich_details('SAT Interno', text, initial_state, identity, before_accept,
                              expected_id='ENVIAR_SAT-dialog_inner')
            return flow.confirm_creation(on_created or (lambda evidence: None))
        return self.rich_details(SAT_ACTIONS[action],text,initial_state,identity,before_accept,
            expected_id='ENVIAR_SAT_EXT-dialog_inner' if action=='technician_sat_external' else None)

    def rich_details(self, expected_title, text, initial_state, identity, before_accept, *, expected_id=None):
        def matching_dialog():
            dialogs = self.reader.dialogs()
            return (len(dialogs) == 1 and
                    (expected_id is None or dialogs[0].get_attribute('id') == expected_id) and
                    normalized(dialogs[0].text.strip().split('\n')[0]) == normalized(expected_title))
        self.reader.wait(lambda d: matching_dialog(), f'detalles de {expected_title}')
        self.check(initial_state, identity)
        dialogs = self.reader.dialogs()
        if not matching_dialog():
            raise RuntimeError('Diálogo SAT ambiguo o de otra acción.')
        dialog_id = dialogs[0].get_attribute('id')
        frames = dialogs[0].find_elements(By.TAG_NAME, 'iframe')
        if len(frames) != 1:
            raise RuntimeError('No se encontró un único editor de detalles SAT.')
        marker = self.reader.response_sequence()
        changed = False
        try:
            self.driver.switch_to.frame(frames[0])
            body = self.driver.find_element(By.ID, 'dijitEditorBody')
            if body.text.strip() != text.strip():
                changed = True
                body.click()
                body.send_keys(Keys.CONTROL, 'a')
                body.send_keys(Keys.BACKSPACE)
                if text:
                    body.send_keys(text)
                body.send_keys(Keys.TAB)
            if body.text.strip() != text.strip():
                raise RuntimeError('El editor SAT no contiene los detalles solicitados.')
        finally:
            self.driver.switch_to.default_content()
        if changed:
            self.reader.wait(lambda _: self.reader.response_sequence() > marker, 'validación del motivo SAT')
        self.check(initial_state, identity)
        dialogs = self.reader.dialogs()
        if len(dialogs) != 1 or dialogs[0].get_attribute('id') != dialog_id or not matching_dialog():
            raise RuntimeError('El diálogo SAT cambió antes de confirmar.')
        buttons = [b for b in dialogs[0].find_elements(By.TAG_NAME, 'button')
                   if b.is_displayed() and b.is_enabled() and normalized(b.text) == 'ok']
        if len(buttons) != 1:
            raise RuntimeError('No se encontró un único OK del formulario SAT.')
        def ready(_):
            self.reader.idle()
            current = self.reader.dialogs()
            if len(current) != 1 or current[0].get_attribute('id') != dialog_id:
                raise RuntimeError('El diálogo SAT cambió antes del OK.')
            matches = [b for b in current[0].find_elements(By.TAG_NAME, 'button')
                       if b.is_displayed() and b.is_enabled() and normalized(b.text) == 'ok']
            if len(matches) != 1:
                return False
            button = matches[0]
            reachable = self.driver.execute_script("const b=arguments[0],r=b.getBoundingClientRect(),e=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);return e===b||b.contains(e)", button)
            return button if reachable else False
        button = self.reader.wait(ready, 'OK SAT sin capa de carga')
        self.check(initial_state, identity)
        before_accept()
        button.click()  # Never retry this confirmation.

    def history_count(self, caption):
        """Read complete native history to distinguish SAT variants sharing ISSUE."""
        self.reader.check_ot()
        self.reader.reject_dialogs()
        link = self.driver.find_element(By.CSS_SELECTOR, 'a[eventtype="ASSIGNWF"]')
        self.driver.execute_script('arguments[0].click()', link)
        self.reader.wait(lambda d: bool(self.reader.dialogs()), 'asignaciones de consulta')
        self.reader.idle()
        dialog = self.reader.dialogs()[0]
        if dialog.get_attribute('id') != 'assignwf-dialog_inner':
            raise RuntimeError('No se abrió la consulta de asignaciones.')
        buttons = [b for b in dialog.find_elements(By.TAG_NAME, 'button')
                   if b.text.strip() == 'Ver historial de flujo de trabajo']
        if len(buttons) != 1:
            raise RuntimeError('No se encontró el historial de consulta.')
        buttons[0].click()
        self.reader.wait(lambda d: any(e.get_attribute('id') == 'historywf-dialog_inner'
                                      for e in self.reader.dialogs()), 'historial de consulta')
        count = 0
        try:
            for page in range(100):
                self.reader.idle()
                self.reader.check_ot()
                dialog = self.driver.find_element(By.ID, 'historywf-dialog_inner')
                descriptions = self.driver.execute_script('return [...arguments[0].querySelectorAll("tr.tablerow")].map(r=>r.cells[4]?.innerText.trim())', dialog)
                count += sum(normalized(d) == normalized(caption) for d in descriptions)
                position = re.search(r'\d+\s*-\s*\d+\s+de\s+\d+', dialog.text)
                following = dialog.find_elements(By.CSS_SELECTOR, 'a[title^="Página siguiente"]')
                if not following or 'next_on' not in following[0].find_element(By.TAG_NAME, 'img').get_attribute('src'):
                    return count
                if not position:
                    raise RuntimeError('Paginación del historial no reconocida.')
                previous = position.group()
                following[0].click()
                self.reader.wait(lambda d: previous not in d.find_element(By.ID, 'historywf-dialog_inner').text,
                                 'siguiente página de historial')
            raise RuntimeError('Historial demasiado extenso; requiere revisión.')
        finally:
            if any(d.get_attribute('id') == 'historywf-dialog_inner' for d in self.reader.dialogs()):
                self.driver.execute_script("sendEvent('dialogcancel','historywf-dialog',null,null)")
                self.reader.wait(lambda d: not self.reader.dialogs(), 'cerrar consulta de historial')
                self.reader.idle()



def default_recovery_store():
    return RecoveryStore()


def _close_session(session):
    if session is not None:
        try:
            session.close()
        except Exception:
            log_exception('No se pudo cerrar la sesión de almacén')


def _identity(session, item):
    identity = session.identity()
    if (not isinstance(identity, dict) or not identity.get('Activo') or not identity.get('Planta') or
            not isinstance(identity.get('Nº de serie'), str)):
        raise RuntimeError('No se pudo identificar de forma fiable el equipo y su planta.')
    if item.serial and not serials_match(item.serial, identity['Nº de serie']):
        raise RuntimeError('El número de serie de la ficha no coincide con la OT seleccionada.')
    return identity


@scheduled('Comprobar reparaciones pendientes', AUTOMATIC)
def reconcile_closed_repairs(records, store, *, session_factory=WarehouseSession):
    from db import apply_observed_status

    resolved = []
    session = None

    def retire():
        nonlocal session
        _close_session(session)
        session = None

    try:
        for index, record in enumerate(records):
            item = recovery_item(record)
            coordinator.checkpoint('Consultar estado e identidad', item.ot, index, len(records), on_pause=retire)
            try:
                if store.get(item.ot) != record:
                    continue
                if session is None:
                    session = session_factory()
                if session.open(item.ot) != 'CLOSE':
                    continue
                if _identity(session, item) != record['identity']:
                    logging.warning('OT %s en CLOSE con identidad distinta. Sigue pendiente.', item.ot)
                    continue
                session.check('CLOSE', record['identity'])
                if store.archive_external_close(record, apply_observed_status):
                    resolved.append(item.ot)
                    logging.info('OT %s: intento %s finalizado por otra vía (CLOSE).',
                                 item.ot, record['operation_id'])
            except JobCancelled:
                raise
            except Exception:
                log_exception('No se pudo conciliar el intento de la OT %s', item.ot)
                if session is None:
                    break
                retire()
    except JobCancelled:
        pass
    finally:
        retire()
    return resolved


def _recover_one(record, store, session_factory, journal, stop, attempts=2):
    item = recovery_item(record); action = record['action']
    result = WarehouseResult(item, status='uncertain', step='Reverificar resultado',
                             completed_steps=4, operation_id=record['operation_id'])
    try:
        current = store.get(item.ot)
        if not current or current['operation_id'] != record['operation_id']:
            return replace(result, detail='El registro pendiente ha cambiado o ya se resolvió. Vuelve a abrir la revisión.')
        record = current
        result = replace(result, generated_sat_ot=record.get('generated_sat_ot', ''),
                         sat_laboratory=record.get('sat_laboratory', ''),
                         step=record.get('last_step') or result.step)
    except Exception as exc:
        return replace(result, detail='No se pudo comprobar el registro pendiente: '+sanitize(str(exc))[:400])
    if preparation_retry_allowed(record):
        return replace(result,status='failed',step='Preparación incompleta',completed_steps=1,
            detail=record.get('last_error','')+' No se llegó a Enrutar. Usa Reintentar preparación para revisar los datos y confirmar un nuevo intento.')
    if stop.is_set():
        return replace(result, detail='Reverificación detenida; la operación sigue pendiente.')
    if record.get('verified_status') == FINAL_STATES[action]:
        journal({'event':'local_recovery_only','ot':item.ot,'action':action,'operation_id':record['operation_id']})
        return replace(result, status='success', step='Estado local pendiente', completed_steps=5,
                       verified_status=record['verified_status'], detail='Resultado ya verificado; solo se reintentará guardar en MD.')
    for attempt in range(attempts):
        if stop.is_set():
            return replace(result, detail='Reverificación detenida; la operación sigue pendiente.')
        session = None
        try:
            coordinator.checkpoint('Reverificación de almacén', item.ot, attempt, attempts)
            journal({'event':'recheck_started','ot':item.ot,'action':action,'attempt':attempt+1,
                     'operation_id':record['operation_id'],'confirmation_replayed':False})
            session = session_factory()
            actual = session.open(item.ot)
            identity = _identity(session, item)
            journal({'event':'recheck_observed','ot':item.ot,'action':action,'actual_state':actual,
                     'identity':identity,'operation_id':record['operation_id']})
            if identity != record['identity']:
                raise RuntimeError('La identidad no coincide con la registrada antes del envío.')
            if actual != FINAL_STATES[action]:
                raise RuntimeError(f'Estado actual {actual}; todavía no se confirma {FINAL_STATES[action]}.')
            final = session.verify(item.ot, FINAL_STATES[action], identity)
            if final != FINAL_STATES[action]:
                raise RuntimeError('La consulta no confirmó el estado final solicitado.')
            if action in SAT_ACTIONS or action in REPAIR_HISTORY:
                before = record.get('history_before')
                if type(before) is not int or before < 0:
                    raise RuntimeError('Falta la evidencia de historial previa al envío SAT; requiere revisión manual.')
                after = session.history_count(ACTIONS[action].native_label)
                journal({'event':'recheck_history','ot':item.ot,'action':action,'before':before,'after':after})
                if after <= before:
                    raise RuntimeError('No hay una nueva entrada de la acción SAT solicitada.')
            if (action == 'receive_sat_internal' and record.get('sat_laboratory')
                    and not record.get('generated_sat_ot')):
                raise RuntimeError('El envío figura en Maximo, pero no se pudo capturar la OT de taller generada. '
                                   'Revisa la OT de SAT interno en Maximo; no se repetirá el envío.')
            if action in REPAIR_HISTORY:
                from technician_repair import verify_saved_repair
                verify_saved_repair(session,record['reviewed_request'])
            store.update(record, 'verified', verified_status=final)
            journal({'event':'recheck_verified','ot':item.ot,'action':action,'actual_state':final,
                     'operation_id':record['operation_id'],'confirmation_replayed':False})
            return replace(result, status='success', step='Operación verificada', completed_steps=5,
                           verified_status=final, detail=f'Reverificada desde una sesión independiente: {final}.')
        except Exception as exc:
            message = sanitize(str(exc)).split('Stacktrace:')[0][:600]
            journal({'event':'recheck_pending','ot':item.ot,'action':action,'attempt':attempt+1,
                     'error_type':type(exc).__name__,'message':message,'operation_id':record['operation_id']})
            original = record.get('last_error','')
            detail = (original+' · Reverificación: ' if original else '')+message+' No se ha repetido la operación.'
            result = replace(result, detail=detail)
        finally:
            _close_session(session)
    return result


@scheduled('Reverificar operaciones de almacén', HIGH)
def reverify_pending(records, *, recovery_store=None, stop=None, progress=None, journal=None,
                     session_factory=WarehouseSession):
    store = recovery_store or default_recovery_store()
    stop, progress = stop or Event(), progress or (lambda i,r: None)
    journal = journal or (lambda e: logging.info('Almacén recuperación: %s', json.dumps(e,ensure_ascii=False)))
    results=[]
    for index, record in enumerate(records):
        progress(index, WarehouseResult(recovery_item(record), status='running', step='Reverificando sin reenviar',
                                       operation_id=record['operation_id'], completed_steps=4))
        result = _recover_one(record, store, session_factory, journal, stop)
        results.append(result); progress(index,result)
    return tuple(results)


@scheduled('Revisar y reintentar Almacén', HIGH)
def retry_warehouse(items, action, *, records=(), previous_results=(), details=None, sat_laboratory='',
                    recovery_store=None, stop=None, progress=None, journal=None, session_factory=WarehouseSession):
    """Explicit user recovery. Automatic rechecks must continue using read-only recovery."""
    if action not in ('receive','dispatch','receive_sat_internal','receive_sat_external'):
        raise ValueError('La recuperación guiada corresponde a procesos de Almacén.')
    items=freeze_items(items)
    store=recovery_store or default_recovery_store()
    stop=stop or Event();progress=progress or (lambda index,result:None)
    journal=journal or (lambda event:logging.info('Recuperación Almacén: %s',json.dumps(sanitize(event),ensure_ascii=False)))
    previous={r.item.ot:r for r in previous_results}
    expected={}
    for record in records:
        ot=record['item']['ot']
        if ot in expected or ot not in {item.ot for item in items} or record['action']!=action:
            raise ValueError('Los intentos pendientes no corresponden a este lote y acción.')
        expected[ot]=record
    results=[]
    for index,item in enumerate(items):
        old=previous.get(item.ot)
        if old and old.status in ('success','already_done') and old.local_status_saved is not False:
            results.append(old)
            continue  # No native action or second local save for already completed batch rows.
        result=WarehouseResult(item,status='uncertain',step='Revisar y reintentar')
        try:
            if stop.is_set():
                result=replace(old or result,status='stopped',detail='Sin procesar: recuperación detenida.')
            else:
                record=store.get(item.ot)
                supplied=expected.get(item.ot)
                if supplied and (not record or record['operation_id']!=supplied['operation_id']):
                    raise RuntimeError('El intento pendiente cambió o ya se resolvió. Actualiza el historial antes de continuar.')
                if record and (not supplied or record['action']!=action or recovery_item(record)!=item):
                    raise RuntimeError('Hay un intento distinto al revisado. No se enviará otra acción.')
                if record is None and old and (old.operation_id or old.local_status_saved is False):
                    raise RuntimeError('No se encuentra la evidencia del intento anterior; no se repetirá la operación.')
                def report(_index,value):
                    progress(index,value)
                if record:
                    progress(index,replace(result,status='running',step='Comprobar estado e historial en Maximo',
                                           operation_id=record['operation_id']))
                    result=_recover_one(record,store,session_factory,journal,stop,attempts=1)
                    if result.status not in ('success','already_done') and not stop.is_set():
                        current=store.get(item.ot)
                        if (current and current['operation_id']==record['operation_id']
                                and warehouse_retry_allowed(current)):
                            request=current['reviewed_request']
                            journal({'event':'warehouse_resume_reviewed','ot':item.ot,'action':action,
                                     'operation_id':record['operation_id'],'previous_step':current.get('last_step',''),
                                     'final_confirmation_replayed':False})
                            result,=run_live([item],action,details={item.ot:request['details']},
                                sat_laboratory=request['sat_laboratory'],warehouse_retries={item.ot:record['operation_id']},
                                stop=stop,progress=report,journal=journal,recovery_store=store,session_factory=session_factory)
                else:
                    # A failed read / unprocessed batch row has no submitted operation to resume.
                    result,=run_live([item],action,details=details,sat_laboratory=sat_laboratory,
                        stop=stop,progress=report,journal=journal,recovery_store=store,session_factory=session_factory)
        except Exception as exc:
            result=replace(result,detail=sanitize(str(exc)).split('Stacktrace:')[0][:600])
        results.append(result)
        progress(index,result)
    return tuple(results)


@scheduled('Operaciones de almacén', HIGH)
def run_live(items, action, *, stop=None, progress=None, journal=None, details=None, sat_laboratory='',
             session_factory=WarehouseSession, recovery_store=None, auto_recheck=True, technician_plans=None, technician_retries=None,
             warehouse_retries=None):
    """Retry reads before routing; after any possible effect, only query the result."""
    if action in REPAIR_HISTORY:
        raise ValueError('Esta reparación requiere su formulario y el flujo de revisión específico.')
    if action not in FINAL_STATES:
        raise ValueError('Esta acción todavía no está validada para ejecución real.')
    if action == 'receive_sat_internal':
        from warehouse_sat_internal import validate_laboratory
        sat_laboratory = validate_laboratory(sat_laboratory)
    items=freeze_items(items);store=recovery_store or default_recovery_store()
    plans = {}
    if action == 'technician_sat_external':
        from technician_sat import reviewed_sat_plans
        supplied = tuple(technician_plans or ())
        if len(supplied) != len(items) or {p.item for p in supplied} != set(items):
            raise ValueError('Falta revisar los datos de todas las OTs del envío técnico.')
        for plan in supplied:
            checked, = reviewed_sat_plans([plan.item], {plan.item.ot: {
                'duration':plan.duration, 'incident':plan.incident, 'reason':plan.reason}}, plan.anomaly_selection)
            plans[plan.item.ot] = checked
        details = {ot:p.reason for ot,p in plans.items()}
    retry_ids = dict(technician_retries or {})
    if retry_ids and (action != 'technician_sat_external' or not set(retry_ids).issubset(plans)):
        raise ValueError('El reintento no corresponde a las OTs revisadas.')
    details={str(ot):str(text).strip() for ot,text in (details or {}).items()}
    warehouse_retry_ids = dict(warehouse_retries or {})
    if warehouse_retry_ids and (ACTIONS[action].role != 'warehouse'
            or not set(warehouse_retry_ids).issubset({item.ot for item in items})):
        raise ValueError('La recuperación no corresponde a las OTs de Almacén revisadas.')
    stop,progress=stop or Event(),progress or (lambda i,r:None)
    journal=journal or (lambda e:logging.info('Almacén: %s',json.dumps(e,ensure_ascii=False)))
    results=[]; session=None
    try:
        for index,item in enumerate(items):
            def retire():
                nonlocal session
                old=session;session=None;_close_session(old)
            coordinator.checkpoint(ACTIONS[action].label,item.ot,index,len(items),on_pause=retire)
            started=time.monotonic();result=WarehouseResult(item);submitted=routed=False;record=None
            journal({'event':'ot_started','ot':item.ot,'action':action,'position':index+1,'total':len(items),
                     'cached_status':item.status,'expected_initial_state':ACTIONS[action].initial_status,
                     'expected_final_state':FINAL_STATES[action],'has_details':bool(details.get(item.ot,''))})
            def step(name,count):
                nonlocal result
                result=replace(result,status='running',step=name,completed_steps=count)
                progress(index,result)
                journal({'event':'step_changed','ot':item.ot,'action':action,'step':name,
                         'elapsed_seconds':round(time.monotonic()-started,3)})
            for attempt in range(2):
                try:
                    if stop.is_set():
                        result=replace(result,status='stopped',detail='Detenida antes de comenzar.');break
                    existing=store.get(item.ot)
                    warehouse_retry = bool(existing and warehouse_retry_ids.get(item.ot)==existing['operation_id']
                                           and existing['action']==action and warehouse_retry_allowed(existing))
                    request = {'kind':'warehouse-v1','action':action,'details':details.get(item.ot,''),
                               'sat_laboratory':sat_laboratory if action=='receive_sat_internal' else ''}
                    if warehouse_retry_ids.get(item.ot) and not warehouse_retry:
                        raise RuntimeError('El intento de Almacén cambió o su confirmación final ya pudo enviarse; solo se puede comprobar el resultado.')
                    if warehouse_retry and existing['reviewed_request'] != request:
                        raise RuntimeError('Los datos del envío cambiaron. La recuperación debe usar el texto y laboratorio originales.')
                    retrying = warehouse_retry or bool(existing and retry_ids.get(item.ot)==existing['operation_id']
                                    and preparation_retry_allowed(existing))
                    if retry_ids.get(item.ot) and not retrying:
                        raise RuntimeError('La preparación pendiente cambió o ya se intentó Enrutar; vuelve a abrir su revisión.')
                    if existing and not retrying:
                        result=replace(result,status='uncertain',step='Operación anterior pendiente',
                            detail='Esta OT tiene una operación pendiente. Usa '+
                            ('Revisar y reintentar' if ACTIONS[action].role=='warehouse' else 'Reverificar')+
                            '; no se enviará otra acción ahora.')
                        journal({'event':'duplicate_blocked','ot':item.ot,'action':action,
                                 'pending_action':existing['action'],'operation_id':existing['operation_id']})
                        break
                    if warehouse_retry:
                        record=existing
                        result=replace(result,operation_id=record['operation_id'],
                                       sat_laboratory=record.get('sat_laboratory',''))
                    step('Abrir ficha',0)
                    if session is None:session=session_factory()
                    actual=session.open(item.ot)
                    journal({'event':'live_status_read','ot':item.ot,'action':action,'actual_state':actual})
                    step('Comprobar OT y estado',1)
                    identity=_identity(session,item)
                    if retrying and identity != existing['identity']:
                        raise RuntimeError('La identidad cambió; no se reintentará la preparación.')
                    if actual==FINAL_STATES[action] and action not in SAT_ACTIONS:
                        final=session.verify(item.ot,FINAL_STATES[action],identity)
                        if final != FINAL_STATES[action]:raise RuntimeError('No se confirmó el estado final.')
                        record=(store.update(existing,'verified',verified_status=final) if warehouse_retry
                                else store.begin(item,action,identity,actual,verified_status=final))
                        result=replace(result,status='already_done',step='Ya estaba completada',completed_steps=5,
                            verified_status=final,operation_id=record['operation_id'],
                            detail=f'La OT ya estaba en {final}; no se ha enviado ninguna acción.')
                        journal({'event':'already_completed','ot':item.ot,'action':action,'actual_state':final})
                        break
                    if actual!=ACTIONS[action].initial_status:
                        raise RuntimeError(f'Estado real {actual}; se requiere {ACTIONS[action].initial_status}.')
                    prior=session.history_count(ACTIONS[action].native_label) if action in SAT_ACTIONS and action != 'technician_sat_external' else None
                    if action in SAT_ACTIONS and action != 'technician_sat_external' and (type(prior) is not int or prior<0):
                        raise RuntimeError('No se pudo leer el historial previo de SAT.')
                    if warehouse_retry and action in SAT_ACTIONS and prior != existing['history_before']:
                        raise RuntimeError('El historial SAT cambió desde el intento anterior. No se repetirá el envío; revisa el resultado en Maximo.')
                    journal({'ot':item.ot,'action':action,'initial_state':actual,'identity':identity,'history_before':prior})
                    session.check(actual,identity);session.reader.reject_dialogs()
                    if action == 'technician_sat_external':
                        from technician_sat import saved_request
                        request = saved_request(plans[item.ot])
                        if retrying:
                            record=store.resume_preparation(existing,request)
                            journal({'event':'reviewed_preparation_retry','ot':item.ot,'operation_id':record['operation_id']})
                        else:
                            record=store.begin(item,action,identity,actual,prior,preparing=True,reviewed_request=request)
                        result=replace(result,operation_id=record['operation_id'])
                        step('Preparar anomalías, horas e incidencia',2)
                        from technician_sat import TechnicianSatPreparer
                        preparer = TechnicianSatPreparer(session.driver,item.ot,
                            progress=lambda text: step(text,2))
                        preparer.prepare(plans[item.ot])
                        journal({'event':'technician_preparation_saved','ot':item.ot,'action':action,
                                 'operation_id':record['operation_id']})
                        session.reader=preparer
                        # Preparation already reopened and verified the saved record natively.
                        # Keep this same browser/login for the history baseline and routing.
                        prior=session.history_count(ACTIONS[action].native_label)
                        if type(prior) is not int or prior<0:
                            raise RuntimeError('No se pudo leer el historial previo de SAT.')
                        record=store.update(record,'preparing',history_before=prior)
                        journal({'event':'technician_route_same_session','ot':item.ot,'action':action,
                                 'operation_id':record['operation_id'],'history_before':prior,
                                 'identity':identity,'actual_state':actual})
                        readiness = preparer.prepare_route()
                        session.check(actual,identity)
                        journal({'event':'technician_route_ready','ot':item.ot,'action':action,
                                 'operation_id':record['operation_id'],'readiness':readiness})
                        journal({'event':'technician_preparation_verified','ot':item.ot,'action':action,
                                 'operation_id':record['operation_id']})
                        record=store.update(record,'route_attempted',route_attempted=True)
                    else:
                        record=(store.resume_warehouse(existing,request) if warehouse_retry
                                else store.begin(item,action,identity,actual,prior,reviewed_request=request))
                        if warehouse_retry:
                            journal({'event':'warehouse_resumed','ot':item.ot,'action':action,
                                     'operation_id':record['operation_id'],'retry_count':record['retry_count'],
                                     'previous_phase':existing['phase'],'final_confirmation_replayed':False})
                        if action == 'receive_sat_internal':
                            record=store.update(record,record['phase'],sat_laboratory=sat_laboratory)
                            result=replace(result,sat_laboratory=sat_laboratory)
                    step('Seleccionar acción',2)
                    result=replace(result,operation_id=record['operation_id'])
                    journal({'event':'route_attempt','ot':item.ot,'action':action,'operation_id':record['operation_id']})
                    routed=True
                    session.driver.find_element(By.ID,'ROUTEWF_WO-MAIN_-tbb_image').click()
                    session.reader.wait(lambda d:bool(session.reader.dialogs()),'selector de enrutado')
                    session.check(actual,identity)
                    option=session.choice(ACTIONS[action].native_label)
                    journal({'event':'option_located','ot':item.ot,'action':action,'option':option})
                    if not option['checked']:
                        session.driver.find_element(By.ID,option['id']).click();session.reader.idle()
                    option=session.choice(ACTIONS[action].native_label)
                    if not option['checked']:raise RuntimeError('Maximo no confirmó la selección de la acción.')
                    session.check(actual,identity);step('Confirmar acción',3)
                    button=session.accept_button()
                    record=store.update(record,'confirmation_attempted',confirmation_attempted=True)
                    journal({'ot':item.ot,'action':action,'confirmation':'sending_once','operation_id':record['operation_id']})
                    submitted=True;button.click()
                    if action in SAT_ACTIONS:
                        step('Completar detalles SAT',3)
                        def mark_details():
                            nonlocal record
                            record=store.update(record,'details_attempted',details_attempted=True)
                            journal({'ot':item.ot,'action':action,'details_confirmation':'sending_once','operation_id':record['operation_id']})
                        if action == 'receive_sat_internal':
                            def created(evidence):
                                nonlocal record, result
                                child = evidence.get('generated_sat_ot', '')
                                if (not isinstance(child, str) or not re.fullmatch(r'\d+', child)
                                        or child == item.ot or evidence.get('sat_laboratory') != sat_laboratory):
                                    raise RuntimeError('La confirmación SAT no identifica la nueva OT y el laboratorio solicitados.')
                                record=store.update(record,record['phase'],**evidence)
                                result=replace(result,generated_sat_ot=child,sat_laboratory=sat_laboratory)
                                journal({'event':'internal_sat_created','ot':item.ot,'action':action,
                                         'operation_id':record['operation_id'],**evidence})
                            evidence=session.sat_details(action,details.get(item.ot,''),actual,identity,
                                mark_details,laboratory=sat_laboratory,on_created=created)
                            if not result.generated_sat_ot:
                                created(evidence)
                        else:
                            session.sat_details(action,details.get(item.ot,''),actual,identity,mark_details)
                    step('Verificar resultado',4)
                    session.reader.wait(lambda d:session.reader.value('Estado')!=actual or not session.reader.dialogs(),
                                        'respuesta de almacén')
                    final=session.verify(item.ot,FINAL_STATES[action],identity)
                    if final != FINAL_STATES[action]:raise RuntimeError('No se confirmó el estado final.')
                    if action in SAT_ACTIONS:
                        after=session.history_count(ACTIONS[action].native_label)
                        journal({'event':'sat_history_checked','ot':item.ot,'action':action,'before':prior,'after':after})
                        if after<=prior:raise RuntimeError('No se confirmó una nueva derivación SAT en el historial.')
                    record=store.update(record,'verified',verified_status=final)
                    journal({'event':'final_state_verified','ot':item.ot,'action':action,'actual_state':final,'operation_id':record['operation_id']})
                    result=replace(result,status='success',step='Operación verificada',completed_steps=5,
                        verified_status=final,operation_id=record['operation_id'],detail=f'Estado real: {actual} → {final}.' +
                        (f' SAT interno {result.sat_laboratory}: OT generada {result.generated_sat_ot}.'
                         if result.generated_sat_ot else ''))
                    break
                except Exception as exc:
                    try:context=session.diagnostic_context() if session is not None else None
                    except Exception as diagnostic_error:context={'unavailable':type(diagnostic_error).__name__}
                    message=sanitize(str(exc))
                    journal({'event':'ot_error','ot':item.ot,'action':action,'step':result.step,
                        'error_type':type(exc).__name__,'message':message,'traceback':sanitize(traceback.format_exc()),
                        'maximo_codes':re.findall(r'BMX[A-Z0-9]+',message),'context':sanitize(context),
                        'route_attempted':routed,'confirmation_attempted':submitted})
                    retire()
                    transient=isinstance(exc,(TimeoutError,ConnectionError,WebDriverException)) or message.startswith('Tiempo agotado:')
                    if not routed and not submitted and record is None and transient and attempt==0:
                        journal({'event':'preparation_retry','ot':item.ot,'action':action,'attempt':2});continue
                    if record is not None:
                        try:
                            record=store.update(record,record['phase'],
                                last_error=message.split('Stacktrace:')[0][:600],last_step=result.step)
                        except Exception:
                            logging.exception('No se pudo conservar el error original de la OT %s',item.ot)
                    incomplete = preparation_retry_allowed(record)
                    result=replace(result,status='failed' if incomplete else 'uncertain' if routed or submitted or record else 'failed',
                        step='Preparación incompleta' if incomplete else result.step,
                        completed_steps=1 if incomplete else result.completed_steps,
                        detail=message.split('Stacktrace:')[0][:600],operation_id=record['operation_id'] if record else '')
                    break
            results.append(result)
            journal({'ot':item.ot,'action':action,'outcome':result.status,'detail':result.detail,
                     'confirmation_attempted':submitted,'verified_status':result.verified_status,
                     'operation_id':result.operation_id,'elapsed_seconds':round(time.monotonic()-started,3)})
            progress(index,result)
        retire()
        if auto_recheck and not stop.is_set():
            for index,result in enumerate(results):
                if result.status!='uncertain' or not result.operation_id:continue
                record=store.get(result.item.ot)
                if record and record['operation_id']==result.operation_id:
                    journal({'event':'second_pass','ot':result.item.ot,'action':action})
                    progress(index,replace(result,status='running',step='Reverificando sin reenviar'))
                    results[index]=_recover_one(record,store,session_factory,journal,stop)
                    progress(index,results[index])
        return tuple(results)
    finally:
        _close_session(session)
