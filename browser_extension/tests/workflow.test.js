const test = require("node:test");
const assert = require("node:assert/strict");

const { pageKind, containsOt, canPrintStatus, isBoixeresClient,
  clientFromWorkorder, isAtmClient, includeReportOrigin, originCompanyFromWorkorder } = require("../workflow_logic.js");

test("only the Maximo WO page and the repair report windows are handled", () => {
  assert.equal(pageKind("https://eam.indraweb.net/maximo/ui/?event=loadapp"), "workorder");
  assert.equal(pageKind("https://eam.indraweb.net/maximo/report?__report=parte_reparacion.rptdesign"), "viewer");
  assert.equal(pageKind("https://eam.indraweb.net/maximo/output?__report=parte_reparacion.rptdesign"), "output");
  assert.equal(pageKind("https://eam.indraweb.net/maximo/report?__report=otro.rptdesign"), null);
  assert.equal(pageKind("https://example.com/maximo/ui/"), null);
});

test("the report must contain the exact OT, not a substring", () => {
  assert.equal(containsOt("Nº orden: 4228010", "4228010"), true);
  assert.equal(containsOt("Nº orden: 14228010", "4228010"), false);
  assert.equal(containsOt("Nº orden: 42280109", "4228010"), false);
  assert.equal(containsOt("Nº orden: 4228011", "4228010"), false);
});

test("a repair report remains available after warehouse closes the OT", () => {
  assert.equal(canPrintStatus("ISSUE"), true);
  assert.equal(canPrintStatus("CLOSE"), true);
  assert.equal(canPrintStatus(" close "), true);
  assert.equal(canPrintStatus("APPR"), false);
  assert.equal(canPrintStatus(""), false);
});

test("Boixeres client recognition ignores case, accents, and repeated spaces", () => {
  assert.equal(isBoixeresClient("TMB BOIXERES"), true);
  assert.equal(isBoixeresClient("  tmb   boixerès  "), true);
  assert.equal(isBoixeresClient("TMB"), false);
});

test("the exact mx47-tb field takes priority, with a Cliente row fallback", () => {
  assert.equal(clientFromWorkorder({ getElementById: id =>
    id === "mx47-tb" ? { value: "TMB BOIXERES" } : null }), "TMB BOIXERES");
  assert.equal(clientFromWorkorder({ getElementById: () => null }), "");
  const label = {
    innerText: "Cliente:",
    getClientRects: () => [1],
    closest: () => ({ innerText: "Cliente: TMB BOIXERES" })
  };
  assert.equal(clientFromWorkorder({ getElementById: () => null,
    querySelectorAll: () => [label] }), "Cliente: TMB BOIXERES");
});

test("report origin uses only the initial location description", () => {
  const fields = new Map([
    ["mx88-tb", { value: " SARBUS " }],
    ["mx88-tb2", { value: " Empresa Sagales " }]
  ]);
  const doc = { getElementById: id => fields.get(id), querySelectorAll: () => [] };
  assert.equal(isAtmClient("Cliente: ATM Autoritat del Transport Metropolità"), true);
  assert.equal(isAtmClient("TMB BOIXERES"), false);
  assert.equal(includeReportOrigin("ATM"), true);
  assert.equal(includeReportOrigin("ATM", { mode: "disabled" }), false);
  assert.equal(includeReportOrigin("FGC", { mode: "all" }), true);
  assert.equal(includeReportOrigin("TMB BOIXERES", { mode: "selected", projects: ["TMB"] }), false);
  assert.equal(originCompanyFromWorkorder(doc), "Sagales");
  fields.set("mx88-tb2", { value: "Empresa:" });
  assert.equal(originCompanyFromWorkorder(doc), "");
  fields.set("mx88-tb2", { value: "Stock Lìnia 9 - Tramo I" });
  assert.equal(originCompanyFromWorkorder(doc), "Stock Lìnia 9 - Tramo I");
  fields.delete("mx88-tb2");
  assert.equal(originCompanyFromWorkorder(doc), "");
});

function chromeHarness() {
  const session = new Map();
  const sent = [];
  const executions = [];
  const downloads = [];
  const removedTabs = [];
  const activatedTabs = [];
  const focusedWindows = [];
  let updatedListener;
  global.chrome = {
    storage: { session: {
      async get(key) { return { [key]: session.get(key) }; },
      async set(values) { for (const [key, value] of Object.entries(values)) session.set(key, value); },
      async remove(key) { session.delete(key); }
    } },
    tabs: {
      async query() { return []; },
      async update(tabId, properties) {
        activatedTabs.push({ tabId, properties });
        return { id: tabId, windowId: 10 };
      },
      async sendMessage(tabId, message) { sent.push({ tabId, message }); },
      async remove(tabId) { removedTabs.push(tabId); },
      onUpdated: { addListener(listener) { updatedListener = listener; } }
    },
    windows: { async update(windowId, properties) { focusedWindows.push({ windowId, properties }); } },
    downloads: { async download(options) { downloads.push(options); return 1; } },
    scripting: { async executeScript(options) {
      executions.push(options);
      if (options.func.name === "reportSelectorStep") {
        return [{ result: options.args[0].operation === "read"
          ? { ok: true, page: { start: 1, end: 2, total: 2 }, signature: "report-page",
              matches: 1, next: false, previous: false }
          : { clicked: true } }];
      }
      return [{ result: { clicked: true, filled: true, buttonId: "mx654-pb", submitted: true,
        updated: true, maximoChanged: true } }];
    } },
    runtime: { onMessage: { addListener() {} } }
  };
  delete require.cache[require.resolve("../service_worker.js")];
  return { ...require("../service_worker.js"), session, sent, executions,
    downloads, removedTabs, activatedTabs, focusedWindows,
    updated: (...args) => updatedListener(...args) };
}

test("the source is activated for both Boixeres variants with either cleanup setting", async () => {
  for (const closeTabs of [false, true]) {
    const { handleMessage, activatedTabs, focusedWindows, removedTabs } = chromeHarness();
    const source = { tab: { id: 1 } };
    const viewer = { tab: { id: 2, openerTabId: 1 } };
    const output = { tab: { id: 3, openerTabId: 2 } };
    const { jobId } = await handleMessage({ type: "START", ot: "4228010",
      client: "TMB BOIXERES", closeTabs }, source);
    await handleMessage({ type: "ACTIVATE_SOURCE", jobId }, source);
    await handleMessage({ type: "CLAIM_VIEWER" }, viewer);
    await handleMessage({ type: "CLAIM_OUTPUT" }, output);
    await handleMessage({ type: "FINISH", jobId }, output);
    await handleMessage({ type: "ACTIVATE_SOURCE", jobId }, source);
    assert.deepEqual(activatedTabs, [
      { tabId: 1, properties: { active: true } },
      { tabId: 1, properties: { active: true } }
    ]);
    assert.deepEqual(focusedWindows, [
      { windowId: 10, properties: { focused: true } },
      { windowId: 10, properties: { focused: true } }
    ]);
    assert.deepEqual(removedTabs, closeTabs ? [2] : []);
    await assert.rejects(handleMessage({ type: "ACTIVATE_SOURCE", jobId }, output), /no pertenece/);
    await assert.rejects(handleMessage({ type: "ACTIVATE_SOURCE", jobId: "stale" }, source), /no pertenece/);
  }
});

test("Maximo's report menu is clicked in the page's JavaScript world", async () => {
  const { handleMessage, executions } = chromeHarness();
  const source = { tab: { id: 1 } };
  const started = await handleMessage({ type: "START", ot: "4228010" }, source);
  await handleMessage({ type: "CLICK_REPORT_MENU", jobId: started.jobId }, source);
  assert.equal(executions.length, 1);
  assert.equal(executions[0].world, "MAIN");
  assert.equal(executions[0].target.tabId, 1);
  await handleMessage({ type: "CLICK_REPAIR_REPORT", jobId: started.jobId }, source);
  assert.equal(executions.length, 3);
  assert.equal(executions[1].world, "MAIN");
  assert.equal(executions[1].target.tabId, 1);
  assert.equal(executions[1].args[0].operation,"read");
  assert.equal(executions[2].args[0].operation,"select");
  await assert.rejects(
    handleMessage({ type: "CLICK_REPORT_MENU", jobId: started.jobId }, { tab: { id: 9 } }),
    /no pertenece/
  );
  await assert.rejects(
    handleMessage({ type: "CLICK_REPAIR_REPORT", jobId: started.jobId }, { tab: { id: 9 } }),
    /no pertenece/
  );
});

test("the repair report click targets Maximo's report-row label", async () => {
  const { handleMessage, executions } = chromeHarness();
  const source = { tab: { id: 1 } };
  const { jobId } = await handleMessage({ type: "START", ot: "4228010" }, source);
  await handleMessage({ type: "CLICK_REPAIR_REPORT", jobId }, source);
  const clicked = [];
  const events = [];
  const label = {
    id: "mx1015_tdrow_[C:0]_ttxt-lb[R:1]",
    textContent: "Parte de reparación",
    getClientRects: () => [1],
    scrollIntoView: () => {},
    focus: () => {},
    dispatchEvent: event => events.push(event.type),
    getAttribute: () => null,
    closest: () => null,
    click: () => clicked.push("Parte de reparación")
  };
  const previousDocument = global.document;
  const previousMouseEvent = global.MouseEvent;
  const previousPointerEvent = global.PointerEvent;
  global.MouseEvent = class { constructor(type) { this.type = type; } };
  global.PointerEvent = class { constructor(type) { this.type = type; } };
  const row={getClientRects:()=>[1],querySelectorAll:()=>[label]};
  const dialog={getClientRects:()=>[1],innerText:"1 - 1 de 1\nParte de reparación",
    querySelectorAll:selector=>selector==="tr.tablerow"?[row]:[]};
  global.document = { querySelectorAll:()=>[], getElementById:id=>
    id==="mx45-tb"?{value:"4228010"}:id==="reportFilesWO_TR-dialog_inner"?dialog:null };
  try {
    const read=executions[0].func({ot:"4228010"});
    assert.deepEqual(executions[0].func({ot:"4228010",operation:"select",expectedSignature:read.signature}),
      { clicked: true, targetId: label.id });
    assert.deepEqual(clicked, ["Parte de reparación"]);
    assert.deepEqual(events, ["pointerdown", "mousedown", "pointerup", "mouseup"]);
  } finally {
    global.document = previousDocument;
    global.MouseEvent = previousMouseEvent;
    global.PointerEvent = previousPointerEvent;
  }
});

test("HTML printing and PDF saving both search technician and warehouse report catalogues", async () => {
  for (const outputFormat of ['html','pdf']) for (const warehouse of [false,true]) {
    const h=chromeHarness();const source={tab:{id:1}};
    const {jobId}=await h.handleMessage({type:'START',ot:'4228010',outputFormat},source);
    let page=0,selected=0;
    chrome.scripting.executeScript=async options=>{
      assert.equal(options.world,'MAIN');
      assert.equal(options.args[0].ot,'4228010');
      const operation=options.args[0].operation;
      if(operation==='read')return [{result:{ok:true,
        page:{start:page+1,end:page+1,total:warehouse?2:1},signature:String(page),
        matches:!warehouse||page===1?1:0,next:warehouse&&page===0,previous:page===1}}];
      if(operation==='next'){page++;return [{result:{clicked:true}}];}
      if(operation==='select'){selected++;return [{result:{clicked:true}}];}
      throw Error('Unexpected operation '+operation);
    };
    const result=await h.handleMessage({type:'CLICK_REPAIR_REPORT',jobId},source);
    assert.equal(result.pagesChecked,warehouse?2:1);
    assert.equal(selected,1);
    assert.equal(h.session.get(h.JOB_KEY).outputFormat,outputFormat);
  }
});

test("the request fills the OT and clicks Enviar in separate page-script calls", async () => {
  const { handleMessage, executions } = chromeHarness();
  const source = { tab: { id: 1 } };
  const { jobId } = await handleMessage({ type: "START", ot: "4228010" }, source);
  assert.deepEqual(await handleMessage({ type: "FILL_REPORT_OT", jobId }, source),
    { filled: true });
  await handleMessage({ type: "CLICK_REPORT_SUBMIT", jobId, buttonId: "mx654-pb" }, source);
  assert.equal(executions[0].world, "MAIN");
  assert.deepEqual(executions[0].args, ["4228010"]);
  assert.equal(executions[1].world, "MAIN");
  assert.deepEqual(executions[1].args, ["mx654-pb"]);
  const previousDocument = global.document;
  const previousInput = global.HTMLInputElement;
  const previousMouseEvent = global.MouseEvent;
  const previousPointerEvent = global.PointerEvent;
  const previousKeyboardEvent = global.KeyboardEvent;
  const events = [];
  let clicked = false;
  class Input {
    set value(value) { this.currentValue = value; }
    get value() { return this.currentValue || ""; }
  }
  const field = new Input();
  Object.assign(field, {
    getClientRects: () => [1],
    getAttribute: name => name === "aria-labelledby" ? "mx2042-lb" :
      name === "db" ? "mx654-pb" : null,
    dispatchEvent: event => events.push(event.type),
    blur: () => {},
    focus: () => {},
    select: () => {}
  });
  const submit = {
    value: "Enviar", getClientRects: () => [1],
    scrollIntoView: () => {}, dispatchEvent: event => events.push(event.type),
    click: () => { clicked = true; }
  };
  global.HTMLInputElement = Input;
  global.MouseEvent = class { constructor(type) { this.type = type; } };
  global.PointerEvent = class { constructor(type) { this.type = type; } };
  global.KeyboardEvent = class { constructor(type) { this.type = type; } };
  global.document = {
    hasFocus: () => true,
    execCommand: (command, _showUi, value) => {
      assert.equal(command, "insertText");
      field.value = value;
      events.push("input");
      return true;
    },
    querySelectorAll: () => [field],
    getElementById: id => id === "mx2042-lb" ? { textContent: "Work order number:" } :
      id === "mx654-pb" ? submit : null
  };
  try {
    assert.deepEqual(executions[0].func("4228010"), { filled: true, buttonId: "mx654-pb" });
    assert.equal(field.value, "4228010");
    assert.equal(clicked, false);
    assert.deepEqual(executions[1].func("mx654-pb"), { submitted: true });
    assert.equal(clicked, true);
    assert.deepEqual(events, ["input", "keyup", "change", "pointerdown", "mousedown", "pointerup", "mouseup"]);
  } finally {
    global.document = previousDocument;
    global.HTMLInputElement = previousInput;
    global.MouseEvent = previousMouseEvent;
    global.PointerEvent = previousPointerEvent;
    global.KeyboardEvent = previousKeyboardEvent;
  }
});

test("an inactive source cannot report a visible OT as successfully filled", async () => {
  const { handleMessage, executions } = chromeHarness();
  const source = { tab: { id: 1 } };
  const { jobId } = await handleMessage({ type: "START", ot: "4228010" }, source);
  await handleMessage({ type: "FILL_REPORT_OT", jobId }, source);
  const previousDocument = global.document;
  global.document = { hasFocus: () => false };
  try {
    const result = executions[0].func("4228010");
    assert.deepEqual(result, { filled: false, reason: "focus" });
    chrome.scripting.executeScript = async () => [{ result }];
    await assert.rejects(handleMessage({ type: "FILL_REPORT_OT", jobId }, source), /no tiene el foco/);
  } finally {
    global.document = previousDocument;
  }
});

test("a missing click result is not misreported as a missing Enviar button", async () => {
  const { handleMessage } = chromeHarness();
  const source = { tab: { id: 1 } };
  const { jobId } = await handleMessage({ type: "START", ot: "4228010" }, source);
  chrome.scripting.executeScript = async () => [{ result: undefined }];
  assert.deepEqual(await handleMessage({ type: "CLICK_REPORT_SUBMIT", jobId,
    buttonId: "mx654-pb" }, source), { submitted: true });
});

test("a missing fill result is left for the source page to verify", async () => {
  const { handleMessage } = chromeHarness();
  const source = { tab: { id: 1 } };
  const { jobId } = await handleMessage({ type: "START", ot: "4228010" }, source);
  chrome.scripting.executeScript = async () => [{ result: undefined }];
  assert.deepEqual(await handleMessage({ type: "FILL_REPORT_OT", jobId }, source),
    { filled: true });
});

test("the source, viewer and HTML output form one print job", async () => {
  const { handleMessage, session, sent, JOB_KEY } = chromeHarness();
  const source = { tab: { id: 1 } };
  const viewer = { tab: { id: 2, openerTabId: 1 } };
  const output = { tab: { id: 3, openerTabId: 2 } };
  const started = await handleMessage({ type: "START", ot: "4228010" }, source);
  assert.equal((await handleMessage({ type: "CLAIM_VIEWER" }, viewer)).ot, "4228010");
  assert.equal((await handleMessage({ type: "CLAIM_OUTPUT" }, output)).ot, "4228010");
  await handleMessage({ type: "FINISH", jobId: started.jobId }, output);
  assert.equal(session.has(JOB_KEY), false);
  assert.equal(sent.at(-1).tabId, 1);
  assert.match(sent.at(-1).message.text, /Parte preparado/);
});

test("TMB BOIXERES HTML jobs advance from the standard part to the stripped variant", async () => {
  const { handleMessage, session, sent, removedTabs, JOB_KEY } = chromeHarness();
  const source = { tab: { id: 1 } };
  const firstViewer = { tab: { id: 2, openerTabId: 1 } };
  const firstOutput = { tab: { id: 3, openerTabId: 2 } };
  const secondViewer = { tab: { id: 4, openerTabId: 1 } };
  const secondOutput = { tab: { id: 5, openerTabId: 4 } };
  const started = await handleMessage({ type: "START", ot: "4228010", outputFormat: "html",
    client: "TMB BOIXERES" }, source);
  assert.equal(started.variantCount, 2);
  assert.equal((await handleMessage({ type: "CLAIM_VIEWER" }, firstViewer)).variantIndex, 0);
  await handleMessage({ type: "CLAIM_OUTPUT" }, firstOutput);
  assert.deepEqual(await handleMessage({ type: "FINISH", jobId: started.jobId }, firstOutput),
    { ok: true, nextVariant: true, closeTabs: false });
  assert.equal(session.get(JOB_KEY).variantIndex, 1);
  assert.equal(session.get(JOB_KEY).viewerTabId, null);
  assert.equal(sent.at(-1).message.type, "NEXT_VARIANT");
  assert.equal((await handleMessage({ type: "CLAIM_VIEWER" }, secondViewer)).variantIndex, 1);
  await handleMessage({ type: "CLAIM_OUTPUT" }, secondOutput);
  await handleMessage({ type: "FINISH", jobId: started.jobId }, secondOutput);
  assert.equal(session.has(JOB_KEY), false);
  assert.equal(sent.at(-1).message.type, "STATUS");
  assert.deepEqual(removedTabs, [], "manual-dialog jobs leave both BIRT tabs open");
});

test("direct-print cleanup closes the BIRT tab only when enabled", async () => {
  const { handleMessage, removedTabs, session, JOB_KEY } = chromeHarness();
  const source = { tab: { id: 1 } };
  const viewer = { tab: { id: 2, openerTabId: 1 } };
  const output = { tab: { id: 3, openerTabId: 2 } };
  const started = await handleMessage({ type: "START", ot: "4228010", outputFormat: "html",
    closeTabs: true }, source);
  await handleMessage({ type: "CLAIM_VIEWER" }, viewer);
  await handleMessage({ type: "CLAIM_OUTPUT" }, output);
  assert.deepEqual(await handleMessage({ type: "FINISH", jobId: started.jobId }, output),
    { ok: true, closeTabs: true });
  assert.deepEqual(removedTabs, [2]);
  assert.equal(session.has(JOB_KEY), false);
});

test("direct Boixeres printing closes each BIRT tab between both variants", async () => {
  const { handleMessage, removedTabs, session, JOB_KEY } = chromeHarness();
  const source = { tab: { id: 1 } };
  const firstViewer = { tab: { id: 2, openerTabId: 1 } };
  const firstOutput = { tab: { id: 3, openerTabId: 2 } };
  const secondViewer = { tab: { id: 4, openerTabId: 1 } };
  const secondOutput = { tab: { id: 5, openerTabId: 4 } };
  const started = await handleMessage({ type: "START", ot: "4228010", outputFormat: "html",
    client: "TMB BOIXERES", closeTabs: true }, source);
  await handleMessage({ type: "CLAIM_VIEWER" }, firstViewer);
  await handleMessage({ type: "CLAIM_OUTPUT" }, firstOutput);
  assert.deepEqual(await handleMessage({ type: "FINISH", jobId: started.jobId }, firstOutput),
    { ok: true, nextVariant: true, closeTabs: true });
  assert.deepEqual(removedTabs, [2]);
  await handleMessage({ type: "CLAIM_VIEWER" }, secondViewer);
  await handleMessage({ type: "CLAIM_OUTPUT" }, secondOutput);
  assert.deepEqual(await handleMessage({ type: "FINISH", jobId: started.jobId }, secondOutput),
    { ok: true, closeTabs: true });
  assert.deepEqual(removedTabs, [2, 4]);
  assert.equal(session.has(JOB_KEY), false);
});

test("Boixeres PDF jobs include the same two native report variants", async () => {
  const { handleMessage } = chromeHarness();
  const job = await handleMessage({ type: "START", ot: "4228010", outputFormat: "pdf",
    client: "TMB BOIXERES" }, { tab: { id: 1 } });
  assert.equal(job.variantCount, 2);
});

test("repair report variants set Maximo's include-technician parameter in the page context", async () => {
  const { handleMessage, executions } = chromeHarness();
  const source = { tab: { id: 1 } };
  const { jobId, variantCount } = await handleMessage({ type: "START", ot: "4228010",
    outputFormat: "html", client: "TMB BOIXERES" }, source);
  assert.equal(variantCount, 2);
  assert.deepEqual(await handleMessage({ type: "SET_REPAIR_INFO", jobId, value: "N" }, source),
    { updated: true, maximoChanged: true });
  assert.equal(executions[0].world, "MAIN");
  assert.deepEqual(executions[0].args, ["N"]);
});

test("repair parameter uses Maximo's YORN lookup to choose N", async () => {
  const { handleMessage, executions } = chromeHarness();
  const source = { tab: { id: 1 } };
  const { jobId } = await handleMessage({ type: "START", ot: "4228010",
    outputFormat: "html", client: "TMB BOIXERES" }, source);
  await handleMessage({ type: "SET_REPAIR_INFO", jobId, value: "N" }, source);

  let lookupOpened = false;
  const field = {
    id: "mx396-ta", value: "S", title: "S", attributes: { linkedimage: "mx396-img" },
    getClientRects: () => [1], getAttribute(name) { return this.attributes[name] || null; },
    closest() { return null; }
  };
  const option = {
    id: "lookup_page3_tdrow_[C:1]_ttxt-lb[R:0]",
    textContent: "N", innerText: "N", getClientRects: () => [1],
    focus() {}, scrollIntoView() {}, click() {}
  };
  const popup = { contains: element => element === field ? false : true,
    getClientRects: () => [1], querySelectorAll: () => [option] };
  const lookup = { getClientRects: () => [1], click() { lookupOpened = true; } };
  const label = { htmlFor: "mx396-ta", textContent: "Incluir nombre y tiempo reparacion:" };
  const previousDocument = global.document;
  global.document = {
    querySelectorAll(selector) {
      if (selector === "input, textarea, select") return [field];
      if (selector === "label[for]") return [label];
      if (selector.startsWith("span[id^='lookup_page']")) return lookupOpened ? [option] : [];
      return [];
    },
    getElementById(id) { return id === "mx396-img" ? lookup : null; },
    documentElement: { dataset: {} }
  };
  try {
    assert.deepEqual(await executions[0].func("N"), {
      updated: true, pendingNativeClick: true, method: "lookup"
    });
    assert.equal(lookupOpened, true);
    assert.equal(global.document.documentElement.dataset.maximoNativeLookupClick, option.id);
  } finally {
    global.document = previousDocument;
  }
});

test("PDF output requests Save As for BIRT's native PDF from the correct viewer", async () => {
  const { handleMessage, handlePdfOutput, session, downloads, JOB_KEY } = chromeHarness();
  const source = { tab: { id: 1 } };
  const viewer = { tab: { id: 2, openerTabId: 1 } };
  await handleMessage({ type: "START", ot: "4228010", outputFormat: "pdf" }, source);
  assert.equal((await handleMessage({ type: "CLAIM_VIEWER" }, viewer)).outputFormat, "pdf");
  const url = "https://eam.indraweb.net/maximo/output?__report=parte_reparacion.rptdesign&__requestid=123";
  mergerEnvironment();
  const bytes = await nativePdf(595);
  const previousFetch = global.fetch;
  global.fetch = async () => ({ ok: true, url, arrayBuffer: async () => bytes.buffer });
  try {
    await handlePdfOutput(3, { url }, { id: 3, openerTabId: 99, url });
    assert.equal(downloads.length, 0);
    await handlePdfOutput(3, { url }, { id: 3, openerTabId: 2, url });
  } finally {
    global.fetch = previousFetch;
  }
  assert.deepEqual(downloads, [{ url, filename: "parte_reparacion_OT4228010.pdf",
    saveAs: true, conflictAction: "uniquify" }]);
  assert.equal(session.has(JOB_KEY), false);
});

test("an unrelated report window cannot claim or finish the job", async () => {
  const { handleMessage } = chromeHarness();
  const started = await handleMessage({ type: "START", ot: "4228010" }, { tab: { id: 1 } });
  await assert.rejects(
    handleMessage({ type: "CLAIM_VIEWER" }, { tab: { id: 9, openerTabId: 8 } }),
    /no pertenece/
  );
  await handleMessage({ type: "CLAIM_VIEWER" }, { tab: { id: 2, openerTabId: 1 } });
  await handleMessage({ type: "CLAIM_OUTPUT" }, { tab: { id: 3, openerTabId: 2 } });
  await assert.rejects(
    handleMessage({ type: "FINISH", jobId: started.jobId }, { tab: { id: 9 } }),
    /no pertenece/
  );
});


test("source activation transfers focus from the panel without clicking the menu", async () => {
  const { handleMessage, executions } = chromeHarness();
  const source = { tab: { id: 1 } };
  const { jobId } = await handleMessage({ type: "START", ot: "4411048" }, source);
  await handleMessage({ type: "ACTIVATE_SOURCE", jobId }, source);
  assert.equal(executions[0].world, "MAIN");
  assert.equal(executions[0].target.tabId, 1);
  const previousDocument = global.document;
  const previousWindow = global.window;
  let focused = false;
  let clicked = false;
  global.window = { focus() {} };
  global.document = { hasFocus: () => focused, querySelectorAll: () => [
    { getClientRects: () => [], focus() { throw Error("Hidden menu"); } },
    { getClientRects: () => [1], focus(options) {
      assert.equal(options.preventScroll, true); focused = true;
    }, click() { clicked = true; } }
  ] };
  try {
    executions[0].func();
    assert.equal(focused, true);
    assert.equal(clicked, false);
  } finally {
    global.document = previousDocument;
    global.window = previousWindow;
  }
});


test("printing releases Edge panel focus only when focusing the page is insufficient", async () => {
  for (const focused of [true, false]) {
    const { handleMessage } = chromeHarness();
    const events = [];
    chrome.scripting.executeScript = async () => {
      events.push("focus-page");
      return [{ result: { focused: events.length > 1 || focused } }];
    };
    chrome.sidePanel = { close: async options => {
      assert.equal(options.windowId, 10); events.push("close-panel");
    } };
    const source = { tab: { id: 1 } };
    const { jobId } = await handleMessage({ type: "START", ot: "4411048" }, source);
    await handleMessage({ type: "ACTIVATE_SOURCE", jobId }, source);
    assert.deepEqual(events, focused ? ["focus-page"] : ["focus-page", "close-panel", "focus-page"]);
    await assert.rejects(handleMessage({ type: "ACTIVATE_SOURCE", jobId }, {tab:{id:2}}), /no pertenece/);
  }
});


const nativePdfLib = require("../vendor/pdf-lib.min.js");
const pdfMerge = require("../pdf_merge.js");
function equipmentSection(doc, page) {
  for (const [text,x,y] of [["Datos del equipo",10,370],["Cliente:",10,350],
      ["ATM",80,350],["Datos orden reparacion",10,320],["Original BIRT",10,200]])
    page.drawText(text,{x,y,size:7});
  const stream=doc.context.flateStream(new TextEncoder().encode(
    `q\n1 0 0 1 10 330 cm\n0 0 m\n${page.getWidth()-20} 0 l\nS\nQ\n`));
  page.node.addContentStream(doc.context.register(stream));
}
async function nativePdf(width) {
  const doc = await nativePdfLib.PDFDocument.create();
  equipmentSection(doc,doc.addPage([width, 400]));
  return doc.save();
}
function mergerEnvironment() {
  global.PDFLib=nativePdfLib;
  global.repairPdfBase64=pdfMerge.repairPdfBase64;
  global.mergeRepairPdfs=pdfMerge.mergeRepairPdfs;
  global.prepareRepairPdf=pdfMerge.prepareRepairPdf;
}

test("PDF cleanup removes the exact BIRT warning from every page with origin data disabled", async () => {
  const h = chromeHarness();
  mergerEnvironment();
  const { BIRT_RESOURCE_NOTICE: notice } = require("../workflow_logic.js");
  const source = { tab: { id: 1 } };
  const viewer = { tab: { id: 2, openerTabId: 1 } };
  const url = "https://eam.indraweb.net/maximo/output?__report=parte_reparacion.rptdesign&__requestid=42";
  const original = await nativePdfLib.PDFDocument.create();
  for (let index = 0; index < 2; index++) {
    const page = original.addPage([595, 842]);
    page.drawText(notice);
    page.drawText("Comentario: " + notice);
    const literal = original.context.flateStream(new TextEncoder().encode(
      "BT\n(" + notice + ")Tj\nET\n"
    ));
    page.node.addContentStream(original.context.register(literal));
  }
  const before = await original.save();
  const previousFetch = global.fetch;
  global.fetch = async () => ({ ok: true, url, arrayBuffer: async () => before.buffer });
  try {
    await h.handleMessage({ type: "START", ot: "3437031", outputFormat: "pdf", client: "ATM",
      includeOriginCompany: false }, source);
    await h.handleMessage({ type: "CLAIM_VIEWER" }, viewer);
    await h.handlePdfOutput(3, { url }, { id: 3, openerTabId: 2, url });
    assert.equal(h.downloads.length, 1);
    const cleaned = await nativePdfLib.PDFDocument.load(h.downloads[0].url);
    assert.equal(cleaned.getPageCount(), 2);
    const hex = text => Buffer.from(text).toString("hex").toUpperCase();
    for (const page of cleaned.getPages()) {
      const content = page.node.Contents().asArray().map(ref =>
        Buffer.from(nativePdfLib.decodePDFRawStream(cleaned.context.lookup(ref)).decode()).toString()
      ).join("\n");
      assert.ok(!content.includes("(" + notice + ")Tj"));
      assert.ok(!content.includes("<" + hex(notice) + "> Tj"));
      assert.ok(content.includes(hex("Comentario: " + notice)));
    }
  } finally {
    global.fetch = previousFetch;
  }
});

test("origin placement rejects unknown layouts and paginates a full first page", async () => {
  global.PDFLib = nativePdfLib;
  const unknown=await nativePdfLib.PDFDocument.create();
  unknown.addPage([595,842]).drawText("An unrelated report");
  await assert.rejects(pdfMerge.prepareRepairPdf(await unknown.save(),"SARBUS"), /Datos del equipo/);
  const full=await nativePdfLib.PDFDocument.create();
  const page=full.addPage([595,842]);
  equipmentSection(full,page);
  page.drawText("Last line of the page",{x:10,y:80,size:7});
  full.addPage([595,842]).drawText("Original second page");
  const continued=await nativePdfLib.PDFDocument.load(await pdfMerge.prepareRepairPdf(await full.save(),"SARBUS"));
  assert.equal(continued.getPageCount(),3);
  assert.deepEqual(continued.getPages().map(p=>p.getSize()),Array.from({length:3},()=>({width:595,height:842})));
});

test("ATM saves the original PDF pages with the company inside equipment data on the first page", async () => {
  const h = chromeHarness();
  mergerEnvironment();
  const source = { tab: { id: 1 } };
  const viewer = { tab: { id: 2, openerTabId: 1 } };
  const url = "https://eam.indraweb.net/maximo/output?__report=parte_reparacion.rptdesign&__requestid=1";
  const original = await nativePdfLib.PDFDocument.create();
  equipmentSection(original,original.addPage([595, 842]));
  original.addPage([595, 842]).drawText("Second page");
  const bytes = await original.save();
  const previousFetch = global.fetch;
  global.fetch = async () => ({ ok: true, url, arrayBuffer: async () => bytes.buffer });
  try {
    await assert.rejects(h.handleMessage({ type: "START", ot: "3437031", client: "ATM",
      includeOriginCompany: true }, source), /Falta la empresa o ubicación inicial/);
    await h.handleMessage({ type: "START", ot: "3437031", outputFormat: "pdf", client: "ATM",
      includeOriginCompany: true, originCompany: "SARBUS" }, source);
    await h.handleMessage({ type: "CLAIM_VIEWER" }, viewer);
    await h.handlePdfOutput(3, { url }, { id: 3, openerTabId: 2, url });
    assert.equal(h.downloads.length, 1);
    assert.equal(h.downloads[0].saveAs, true);
    const report = await nativePdfLib.PDFDocument.load(h.downloads[0].url);
    assert.deepEqual(report.getPages().map(page => page.getSize()),
      [{ width: 595, height: 842 }, { width: 595, height: 842 }]);
    const pageTextOperators = page => page.node.Contents().asArray().map(ref =>
      Buffer.from(nativePdfLib.decodePDFRawStream(report.context.lookup(ref)).decode()).toString()
    ).join("\n");
    const asHex = text => Buffer.from(text, "latin1").toString("hex").toUpperCase();
    assert.ok(pageTextOperators(report.getPage(0)).includes(asHex("Origen:")));
    assert.ok(pageTextOperators(report.getPage(0)).includes(asHex("SARBUS")));
    assert.ok(!pageTextOperators(report.getPage(1)).includes(asHex("SARBUS")));
  } finally {
    global.fetch = previousFetch;
  }
});

test("Boixeres saves one combined PDF, preserving variant/page order with one filename prompt", async () => {
  const h=chromeHarness();mergerEnvironment();
  const previousFetch=global.fetch;
  const source={tab:{id:1}};
  const url="https://eam.indraweb.net/maximo/output?__report=parte_reparacion.rptdesign&__requestid=";
  const parts=[await nativePdf(200),await nativePdf(300)];
  chrome.tabs.query=async()=>[
    {id:1,url:'https://eam.indraweb.net/maximo/ui/'},
    {id:2,openerTabId:1,url:'https://eam.indraweb.net/maximo/report?__report=parte_reparacion.rptdesign'},
    {id:3,openerTabId:2,url:url+'1'}];
  const sendMessage=chrome.tabs.sendMessage;
  chrome.tabs.sendMessage=async (id,message)=>{
    if(message.type==='NEXT_VARIANT')assert.deepEqual(h.removedTabs,[3,2]);
    return sendMessage(id,message);
  };
  const requests=[];
  global.fetch=async (requested,options)=>{
    requests.push([requested,options]);
    const bytes=parts[requests.length-1];
    return {ok:true,url:requested,arrayBuffer:async()=>bytes.buffer};
  };
  try {
    await h.handleMessage({type:"START",ot:"4228010",outputFormat:"pdf",client:"TMB BOIXERES",
      includeOriginCompany:true,originCompany:"TALLER"},source);
    await h.handleMessage({type:"CLAIM_VIEWER"},{tab:{id:2,openerTabId:1}});
    await h.handlePdfOutput(3,{url:url+"1"},{id:3,openerTabId:2,url:url+"1"});
    assert.equal(h.downloads.length,0,"the first variant must not open Save As");
    assert.equal(h.session.get(h.JOB_KEY).variantIndex,1);
    assert.equal(h.sent.at(-1).message.type,"NEXT_VARIANT");
    // A restarted MV3 worker recovers the first PDF from session storage.
    delete require.cache[require.resolve("../service_worker.js")];
    const restarted=require("../service_worker.js");
    await restarted.handleMessage({type:"CLAIM_VIEWER"},{tab:{id:4,openerTabId:1}});
    await restarted.handlePdfOutput(5,{url:url+"2"},{id:5,openerTabId:4,url:url+"2"});
    assert.equal(h.downloads.length,1);
    const download=h.downloads[0];
    assert.equal(download.filename,"parte_reparacion_OT4228010.pdf");
    assert.equal(download.saveAs,true);assert.equal(download.conflictAction,"uniquify");
    assert.match(download.url,/^data:application\/pdf;base64,/);
    const merged=await nativePdfLib.PDFDocument.load(download.url);
    assert.deepEqual(merged.getPages().map(p=>p.getWidth()),[200,300]);
    const label = Buffer.from("TALLER").toString("hex").toUpperCase();
    for (const page of merged.getPages()) {
      const content = page.node.Contents().asArray().map(ref =>
        Buffer.from(nativePdfLib.decodePDFRawStream(merged.context.lookup(ref)).decode()).toString()
      ).join("\n");
      assert.ok(content.includes(label));
    }
    assert.equal(h.session.has(h.JOB_KEY),false);
    assert.equal(requests.length,2);
    assert.ok(requests.every(([,options])=>options.credentials==="include"));
    assert.match(h.sent.at(-1).message.text,/ambas variantes/);
    assert.deepEqual(h.removedTabs,[3,2],"BIRT preview and its viewer close before generating the next variant");
  } finally {global.fetch=previousFetch;}
});

test("a missing/expired or invalid Boixeres PDF never downloads a misleading partial combined report", async () => {
  const h=chromeHarness();mergerEnvironment();
  const previousFetch=global.fetch;
  const url="https://eam.indraweb.net/maximo/output?__report=parte_reparacion.rptdesign";
  global.fetch=async()=>({ok:true,url,arrayBuffer:async()=>new TextEncoder().encode("<html>Login</html>").buffer});
  try {
    await h.handleMessage({type:"START",ot:"4228010",outputFormat:"pdf",client:"TMB BOIXERES"},{tab:{id:1}});
    await h.handleMessage({type:"CLAIM_VIEWER"},{tab:{id:2,openerTabId:1}});
    await h.handlePdfOutput(3,{url},{id:3,openerTabId:2,url});
    assert.equal(h.downloads.length,0);assert.equal(h.session.has(h.JOB_KEY),false);
    assert.match(h.sent.at(-1).message.text,/PDF válido/);
    assert.equal(h.sent.filter(e=>e.message.type==="NEXT_VARIANT").length,0);
  } finally {global.fetch=previousFetch;}
});

test("failure obtaining the second Boixeres PDF does not save the first as a complete result", async () => {
  const h=chromeHarness();mergerEnvironment();
  const previousFetch=global.fetch;
  const url="https://eam.indraweb.net/maximo/output?__report=parte_reparacion.rptdesign";
  const bytes=await nativePdf(200);let calls=0;
  global.fetch=async()=>{if(calls++)throw new Error("Connection lost");return {ok:true,url,arrayBuffer:async()=>bytes.buffer};};
  try {
    await h.handleMessage({type:"START",ot:"4228010",outputFormat:"pdf",client:"TMB BOIXERES"},{tab:{id:1}});
    await h.handleMessage({type:"CLAIM_VIEWER"},{tab:{id:2,openerTabId:1}});
    await h.handlePdfOutput(3,{url},{id:3,openerTabId:2,url});
    await h.handleMessage({type:"CLAIM_VIEWER"},{tab:{id:4,openerTabId:1}});
    await h.handlePdfOutput(5,{url},{id:5,openerTabId:4,url});
    assert.equal(h.downloads.length,0);assert.equal(h.session.has(h.JOB_KEY),false);
    assert.match(h.sent.at(-1).message.text,/Connection lost/);
  } finally {global.fetch=previousFetch;}
});


test("PDF cleanup never closes a preview the user navigated elsewhere", async () => {
  const h=chromeHarness();mergerEnvironment();
  const previousFetch=global.fetch;
  const url="https://eam.indraweb.net/maximo/output?__report=parte_reparacion.rptdesign";
  const bytes=await nativePdf(200);
  chrome.tabs.query=async()=>[{id:3,openerTabId:2,url:'https://eam.indraweb.net/maximo/ui/'}];
  global.fetch=async()=>({ok:true,url,arrayBuffer:async()=>bytes.buffer});
  try {
    await h.handleMessage({type:"START",ot:"4228010",outputFormat:"pdf",client:"TMB BOIXERES"},{tab:{id:1}});
    await h.handleMessage({type:"CLAIM_VIEWER"},{tab:{id:2,openerTabId:1}});
    await h.handlePdfOutput(3,{url},{id:3,openerTabId:2,url});
    assert.deepEqual(h.removedTabs,[]);assert.equal(h.downloads.length,0);
    assert.match(h.sent.at(-1).message.text,/ventana ajena/);
    assert.equal(h.sent.filter(e=>e.message.type==='NEXT_VARIANT').length,0);
  } finally {global.fetch=previousFetch;}
});


test("the stamp survives both Boixeres variants and is excluded from native PDF", async () => {
  for(const format of ["html","pdf"]) {
    const h=chromeHarness();
    const source={tab:{id:1}},viewer={tab:{id:2,openerTabId:1}},output={tab:{id:3,openerTabId:2}};
    const start=await h.handleMessage({type:"START",ot:"4443840",client:"TMB BOIXERES",outputFormat:format,irreparableStamp:true},source);
    assert.equal(start.variantCount,2);
    await h.handleMessage({type:"CLAIM_VIEWER"},viewer);
    let claim=await h.handleMessage({type:"CLAIM_OUTPUT"},output);
    assert.equal(claim.irreparableStamp,format==="html");
    if(format==="html") {
      await h.handleMessage({type:"FINISH",jobId:start.jobId},output);
      await h.handleMessage({type:"CLAIM_VIEWER"},viewer);
      claim=await h.handleMessage({type:"CLAIM_OUTPUT"},output);
      assert.equal(claim.irreparableStamp,true);
    }
  }
});
