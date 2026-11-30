(function (root) {
  "use strict";

  // Self-contained: Chrome serializes this function into Maximo's MAIN world.
  function reportSelectorStep({ operation = "read", ot, expectedSignature } = {}) {
    const visible = element => Boolean(element?.getClientRects().length &&
      (typeof getComputedStyle !== "function" || getComputedStyle(element).visibility !== "hidden"));
    const normalize = text => String(text || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "")
      .replace(/\s+/g, " ").replace(/[:：]\s*$/, "").trim().toLowerCase();
    const labels = [...document.querySelectorAll("label[for]")].filter(visible);
    const caption = labels.find(label => normalize(label.textContent) === "orden de trabajo");
    const source = caption ? document.getElementById(caption.htmlFor) : document.getElementById("mx45-tb");
    if (!source || String(source.value || "").trim() !== String(ot || "").trim())
      return { ok: false, reason: "ot" };
    const dialog = document.getElementById("reportFilesWO_TR-dialog_inner");
    if (!visible(dialog)) return { ok: false, reason: "dialog" };
    if ([...document.querySelectorAll('[role="dialog"]')].some(element => visible(element) && element !== dialog))
      return { ok: false, reason: "modal" };
    const rows = [...dialog.querySelectorAll("tr.tablerow")].filter(visible);
    const entries = rows.map(row => [...row.querySelectorAll("span[id]")].filter(element =>
      visible(element) && element.id.includes("_tdrow_") && /_ttxt-lb\[R:\d+\]$/.test(element.id)));
    const pager = direction => [...dialog.querySelectorAll("a[title], button[title]")].filter(element =>
      visible(element) && normalize(element.title || element.getAttribute("title")).startsWith(`pagina ${direction}`) &&
      !element.disabled && element.getAttribute("aria-disabled") !== "true" &&
      ![...element.querySelectorAll("img")].some(image => /_(?:off|disabled)\./i.test(image.src || "")));
    const next = pager("siguiente"), previous = pager("anterior");
    const positions = [...String(dialog.innerText || "").matchAll(/\b(\d+)\s*-\s*(\d+)\s+de\s+(\d+)\b/g)];
    if (positions.length > 1) return { ok: false, reason: "pagination" };
    let page;
    if (positions.length === 1) {
      const [, start, end, total] = positions[0];
      page = { start: Number(start), end: Number(end), total: Number(total) };
    } else if (!next.length && !previous.length && rows.length) {
      page = { start: 1, end: rows.length, total: rows.length };
    } else return { ok: false, reason: "pagination" };
    if (!(page.total === 0 && rows.length === 0) &&
        (page.start < 1 || page.end < page.start || page.end > page.total ||
         page.end - page.start + 1 !== rows.length || entries.some(row => !row.length)))
      return { ok: false, reason: "incomplete" };
    const matches = entries.flat().filter(element => normalize(element.textContent) === "parte de reparacion");
    const signature = JSON.stringify([page, entries.map(row => row.map(element => normalize(element.textContent)))]);
    const state = { ok: true, page, signature, matches: matches.length,
      next: next.length === 1, previous: previous.length === 1 };
    if (operation === "read") return state;
    if (expectedSignature !== signature) return { ok: false, reason: "changed" };
    if (operation === "next" || operation === "previous") {
      const buttons = operation === "next" ? next : previous;
      if (buttons.length !== 1) return { ok: false, reason: "pager" };
      buttons[0].click(); // One page turn; never repeat a click after a lost response.
      return { ...state, clicked: true };
    }
    if (operation !== "select" || matches.length !== 1) return { ok: false, reason: "ambiguous" };
    const target = matches[0];
    if (target.getAttribute("aria-disabled") === "true" || target.closest("tr")?.getAttribute("aria-disabled") === "true")
      return { ok: false, reason: "disabled" };
    target.scrollIntoView({ block: "center" });
    target.focus?.();
    const options = { bubbles: true, cancelable: true, composed: true, button: 0 };
    if (typeof PointerEvent === "function")
      target.dispatchEvent(new PointerEvent("pointerdown", { ...options, buttons: 1, pointerId: 1, pointerType: "mouse", isPrimary: true }));
    target.dispatchEvent(new MouseEvent("mousedown", { ...options, buttons: 1 }));
    if (typeof PointerEvent === "function")
      target.dispatchEvent(new PointerEvent("pointerup", { ...options, buttons: 0, pointerId: 1, pointerType: "mouse", isPrimary: true }));
    target.dispatchEvent(new MouseEvent("mouseup", { ...options, buttons: 0 }));
    target.click();
    return { clicked: true, targetId: target.id };
  }

  async function selectRepairReport(execute, assertCurrent, { timeoutMs = 15000, pollMs = 150, maxPages = 40 } = {}) {
    const failure = reason => new Error({
      ot: "La ficha cambió durante la selección del informe. No se abrirá otro parte.",
      dialog: "Ya no está abierta «Informes y programaciones».",
      changed: "La lista de informes cambió durante la búsqueda. Vuelve a preparar el parte.",
      pager: "No se puede recorrer de forma segura la lista completa de informes.",
      ambiguous: "Hay varias coincidencias de «Parte de reparación». No se seleccionará un informe ambiguo.",
      disabled: "«Parte de reparación» no está habilitado para este usuario.",
      modal: "Hay otro diálogo abierto sobre la lista de informes. Complétalo o ciérralo antes de preparar otro parte.",
      pagination: "No se pudo reconocer la paginación de los informes.",
      incomplete: "Maximo devolvió una página de informes incompleta."
    }[reason] || "No se pudo leer la lista de informes de Maximo.");
    const step = async parameters => {
      await assertCurrent();
      return execute(parameters);
    };
    async function ready(old, direction) {
      const started = Date.now();
      let last;
      do {
        last = await step({ operation: "read" });
        if (last?.reason === "ot" || last?.reason === "modal") throw failure(last.reason);
        if (last?.ok && (!old || last.signature !== old.signature)) {
          if (old && (last.page.total !== old.page.total ||
              (direction === "next" ? last.page.start !== old.page.end + 1 : last.page.end !== old.page.start - 1)))
            throw failure("changed");
          return last;
        }
        if (Date.now() - started >= timeoutMs) break;
        await new Promise(resolve => setTimeout(resolve, pollMs));
      } while (Date.now() - started <= timeoutMs);
      throw new Error(old ? "Tiempo agotado: Maximo no confirmó el cambio de página de informes. No se repetirá el clic."
        : failure(last?.reason).message);
    }
    async function turn(direction, current) {
      const response = await step({ operation: direction, expectedSignature: current.signature });
      if (!response?.clicked) throw failure(response?.reason);
      return ready(current, direction);
    }
    let current = await ready();
    let turns = 0;
    while (current.page.start > 1) {
      if (++turns > maxPages) throw failure("pagination");
      current = await turn("previous", current);
    }
    const found = [];
    let pages = 0;
    for (;;) {
      if (++pages > maxPages) throw failure("pagination");
      if (current.matches > 1 || (current.matches && found.length)) throw failure("ambiguous");
      if (current.matches === 1) found.push(current);
      if (current.page.end === current.page.total) break;
      current = await turn("next", current);
    }
    if (found.length !== 1)
      throw new Error(`No se encontró «Parte de reparación» tras revisar ${pages} página(s) de informes.`);
    const target = found[0];
    while (current.page.start !== target.page.start) {
      if (++turns > maxPages * 2) throw failure("pagination");
      current = await turn("previous", current);
    }
    if (current.signature !== target.signature || current.matches !== 1) throw failure("changed");
    const selected = await step({ operation: "select", expectedSignature: target.signature });
    if (!selected?.clicked) throw failure(selected?.reason);
    return { clicked: true, pagesChecked: pages };
  }

  const api = { reportSelectorStep, selectRepairReport };
  root.MaximoReportSelector = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
