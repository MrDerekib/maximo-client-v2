"""Native SAT Interno dialog, laboratory lookup and creation acknowledgement."""
import re

from selenium.webdriver.common.by import By
from workorder_start import normalized


# Catalogue observed on 2026-11-30. Execution always validates the live lookup.
INTERNAL_SAT_LABS = (
    ('LAB-ARA', 'Laboratorio de Aranjuez (SITE)'),
    ('LAB-BAD', 'Laboratorio de Badalona (SITE)'),
    ('LAB-BIL', 'Laboratorio de Bilbao (SITE)'),
    ('LAB-JAE', 'Laboratorio Jaen'),
    ('LAB-MMAD', 'Laboratorio de Metro Madrid'),
    ('LAB-RMAD', 'Laboratorio Renfe Madrid (SITE)'),
    ('LAB-VLC', 'Laboratorio de Valencia (SITE)'),
)


def validate_laboratory(value):
    code = str(value or '').strip().upper()
    if not re.fullmatch(r'LAB-[A-Z0-9]{1,4}', code):
        raise ValueError('Selecciona el laboratorio de destino del SAT interno.')
    return code


def generated_order(message):
    """Require the native success code and an unambiguous generated OT."""
    matches = re.findall(r'Se ha generado la OT\s+(\d+)\b', message)
    if 'BMXZZ7123I' not in message or len(matches) != 1:
        raise RuntimeError('Maximo no confirmó la creación de la OT de SAT interno: ' + message[:600])
    return matches[0]


class InternalSatFlow:
    def __init__(self, session):
        self.session = session
        self.driver = session.driver
        self.reader = session.reader
        self.laboratory = ''
        self.laboratories = ()

    def dialog(self, dialog_id):
        matches = [d for d in self.reader.dialogs() if d.get_attribute('id') == dialog_id]
        return matches[0] if len(matches) == 1 else None

    def form(self):
        dialog = self.dialog('ENVIAR_SAT-dialog_inner')
        if dialog is None or normalized(dialog.text.split('\n')[0]) != 'sat interno':
            return None
        return dialog

    def laboratory_field(self):
        form = self.form()
        if form is None:
            raise RuntimeError('No se muestra el formulario SAT Interno esperado.')
        fields = self.driver.execute_script(r"""
            const norm=t=>String(t||'').normalize('NFKD').replace(/[\u0300-\u036f]/g,'')
                .replace(/[ *:]/g,'').toLowerCase();
            return [...arguments[0].querySelectorAll('input[type=text]')].filter(e=>
                e.getClientRects().length && norm((e.getAttribute('aria-labelledby')||'')
                .split(/\s+/).map(id=>document.getElementById(id)?.textContent||'').join(' '))
                ==='laboratorioreparacion');
        """, form)
        if len(fields) != 1:
            raise RuntimeError('No hay un único campo Laboratorio reparación en SAT Interno.')
        return fields[0]

    def lookup_page(self):
        dialog = self.dialog('lookup_VALUELIST-dialog_inner')
        if dialog is None:
            raise RuntimeError('No se muestra la selección de laboratorios.')
        position = re.search(r'\b(\d+)\s*-\s*(\d+)\s+de\s+(\d+)\b', dialog.text)
        if not position:
            raise RuntimeError('No se puede comprobar la paginación de laboratorios.')
        rows = self.driver.execute_script("""
            return [...arguments[0].querySelectorAll('tr.tablerow')].map(r=>{
                const cells=[...r.querySelectorAll('span[id]')];
                const code=cells.find(e=>e.id.includes('[C:0]')&&e.id.includes('ttxt-lb'));
                const description=cells.find(e=>e.id.includes('[C:1]')&&e.id.includes('ttxt-lb'));
                return {code:code?.textContent.trim(),description:description?.textContent.trim(),id:code?.id};
            });
        """, dialog)
        start, end, total = map(int, position.groups())
        if (not rows or end-start+1 != len(rows) or not 1 <= start <= end <= total
                or any(not r.get('code') or not r.get('description') or not r.get('id') for r in rows)):
            raise RuntimeError('La lista de laboratorios está incompleta; no se enviará el SAT.')
        return (start, end, total), rows

    def turn_page(self, direction, old_position):
        dialog = self.dialog('lookup_VALUELIST-dialog_inner')
        links = [a for a in dialog.find_elements(By.CSS_SELECTOR, f'a[title^="Página {direction}"]')
                 if a.is_displayed() and a.is_enabled() and a.get_attribute('aria-disabled') != 'true']
        if len(links) != 1:
            raise RuntimeError('No se puede recorrer la lista completa de laboratorios.')
        links[0].click()
        self.reader.wait(lambda _: self.lookup_page()[0] != old_position, 'página de laboratorios')

    def select_laboratory(self, laboratory, initial_state, identity):
        self.laboratory = validate_laboratory(laboratory)
        self.reader.wait(lambda _: self.form() is not None, 'formulario SAT Interno')
        self.session.check(initial_state, identity)
        field = self.laboratory_field()
        lookup = field.get_attribute('li') or field.get_attribute('linkedimage')
        if not lookup:
            raise RuntimeError('No se encontró la lupa de Laboratorio reparación.')
        self.driver.find_element(By.ID, lookup).click()
        self.reader.wait(lambda _: self.dialog('lookup_VALUELIST-dialog_inner') is not None,
                         'lista de laboratorios SAT internos')
        catalogue = {}
        next_start = 1
        for _ in range(100):
            position, rows = self.lookup_page()
            if position[0] != next_start:
                raise RuntimeError('La lista de laboratorios no comienza en la página esperada.')
            for row in rows:
                if row['code'] in catalogue:
                    raise RuntimeError('Hay laboratorios duplicados en la lista de Maximo.')
                catalogue[row['code']] = row['description']
            if position[1] == position[2]:
                break
            next_start = position[1]+1
            self.turn_page('siguiente', position)
        else:
            raise RuntimeError('La lista de laboratorios es demasiado extensa.')
        if len(catalogue) != position[2] or self.laboratory not in catalogue:
            raise RuntimeError('El laboratorio seleccionado no está disponible en la lista completa de Maximo.')
        self.laboratories = tuple(catalogue.items())
        for _ in range(100):
            position, rows = self.lookup_page()
            match = next((r for r in rows if r['code'] == self.laboratory), None)
            if match:
                self.driver.find_element(By.ID, match['id']).click()
                break
            if position[0] == 1:
                raise RuntimeError('No se pudo localizar el laboratorio seleccionado.')
            self.turn_page('anterior', position)
        else:
            raise RuntimeError('No se pudo regresar a la página del laboratorio seleccionado.')
        self.reader.wait(lambda _: self.dialog('lookup_VALUELIST-dialog_inner') is None
                         and self.laboratory_field().get_attribute('value').strip() == self.laboratory,
                         'laboratorio SAT seleccionado')
        self.session.check(initial_state, identity)

    def confirm_creation(self, on_created):
        self.reader.wait(lambda _: self.dialog('msgbox-dialog_inner') is not None,
                         'confirmación de la nueva OT de SAT interno')
        dialog = self.dialog('msgbox-dialog_inner')
        evidence = {'sat_laboratory': self.laboratory, 'generated_sat_ot': generated_order(dialog.text),
                    'sat_laboratories': self.laboratories}
        # Persist the generated OT BEFORE dismissing its only explicit confirmation.
        on_created(evidence)
        buttons = [b for b in dialog.find_elements(By.TAG_NAME, 'button')
                   if b.is_displayed() and b.is_enabled() and normalized(b.text) == 'aceptar']
        if len(buttons) != 1:
            raise RuntimeError('No hay un único Aceptar para la confirmación de SAT interno.')
        buttons[0].click()  # Informational acknowledgement, never replay the SAT submission.
        self.reader.wait(lambda _: self.dialog('msgbox-dialog_inner') is None,
                         'cerrar confirmación de SAT interno')
        return evidence
