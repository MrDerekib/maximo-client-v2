const test=require('node:test');
const assert=require('node:assert/strict');
const {selectRepairReport}=require('../report_selector.js');

function catalogue(pages,{initial=0,stalled=false,delayReads=0}={}) {
  let page=initial,pending=null,remaining=0;
  const calls=[];let selections=0;
  const total=pages.reduce((count,rows)=>count+rows.length,0);
  function read() {
    if(pending!==null && remaining--<=0){page=pending;pending=null;}
    const start=pages.slice(0,page).reduce((count,rows)=>count+rows.length,1);
    const rows=pages[page];
    return {ok:true,page:{start,end:start+rows.length-1,total},signature:JSON.stringify([page,rows]),
      matches:rows.filter(name=>name==='Parte de reparación').length,
      previous:page>0,next:page<pages.length-1};
  }
  async function execute(parameters) {
    calls.push(parameters.operation);
    if(parameters.operation==='read')return read();
    const current=read();
    if(parameters.expectedSignature!==current.signature)return {ok:false,reason:'changed'};
    if(parameters.operation==='select'){selections++;return {clicked:true};}
    if(!stalled){pending=page+(parameters.operation==='next'?1:-1);remaining=delayReads;}
    return {clicked:true};
  }
  return {execute,calls,read,get selections(){return selections;}};
}
const run=(fixture,options={})=>selectRepairReport(fixture.execute,async()=>{},
  {pollMs:0,timeoutMs:100,...options});

test('technician report on the first page is selected by name, independently of its row',async()=>{
  for(const names of [['Parte de reparación','Otro'],['Otro','Más','Parte de reparación']]){
    const fixture=catalogue([names]);
    assert.deepEqual(await run(fixture),{clicked:true,pagesChecked:1});
    assert.equal(fixture.selections,1);
    assert.deepEqual(fixture.calls,['read','select']);
  }
});
test('warehouse scans both pages and selects the repair part once',async()=>{
  const fixture=catalogue([
    ['Actividad','Detalle órdenes','Informe Boixeres','Preventivos','Parte de instalación'],
    ['Parte de reparación','Work Order Details']]);
  assert.deepEqual(await run(fixture),{clicked:true,pagesChecked:2});
  assert.equal(fixture.selections,1);
  assert.deepEqual(fixture.calls,['read','next','read','select']);
});
test('a dialog reopened on page two is searched from the beginning for the next copy',async()=>{
  const fixture=catalogue([['Otro'],['Parte de reparación']],{initial:1});
  await run(fixture);
  assert.equal(fixture.selections,1);
  assert.deepEqual(fixture.calls,['read','previous','read','next','read','select']);
});
test('a first-page match is reselected only after checking the entire catalogue',async()=>{
  const fixture=catalogue([['Parte de reparación'],['Otro']]);
  await run(fixture);
  assert.deepEqual(fixture.calls,['read','next','read','previous','read','select']);
});
test('a delayed page response is awaited without repeating the page click',async()=>{
  const fixture=catalogue([['Otro'],['Parte de reparación']],{delayReads:2});
  await run(fixture);
  assert.equal(fixture.calls.filter(operation=>operation==='next').length,1);
  assert.equal(fixture.selections,1);
});
test('a lost page response times out without replaying the click or selecting another report',async()=>{
  const fixture=catalogue([['Otro'],['Parte de reparación']],{stalled:true});
  await assert.rejects(run(fixture,{timeoutMs:0}),/no confirmó el cambio de página/);
  assert.equal(fixture.calls.filter(operation=>operation==='next').length,1);
  assert.equal(fixture.selections,0);
});
test('missing and duplicate repair reports never produce a selection',async()=>{
  for(const pages of [[['Otro'],['Work Order Details']],
      [['Parte de reparación'],['Parte de reparación']],[['Parte de reparación','Parte de reparación']]]){
    const fixture=catalogue(pages);
    await assert.rejects(run(fixture),/No se encontró|varias coincidencias/);
    assert.equal(fixture.selections,0);
  }
});
test('a changed work order or cancelled print job prevents selecting the report',async()=>{
  await assert.rejects(selectRepairReport(async()=>({ok:false,reason:'ot'}),async()=>{}),/ficha cambió/);
  const fixture=catalogue([['Parte de reparación']]);
  let checks=0;
  await assert.rejects(selectRepairReport(fixture.execute,async()=>{
    if(++checks>1)throw Error('Trabajo cancelado');
  }),/Trabajo cancelado/);
  assert.equal(fixture.selections,0);
});
test('a changed catalogue and an unavailable next-page control stop preparation',async()=>{
  const fixture=catalogue([['Otro'],['Parte de reparación']]);
  const execute=async parameters=>{
    const result=await fixture.execute(parameters);
    if(parameters.operation==='read'&&result.page.start===2)result.page.total=20;
    return result;
  };
  await assert.rejects(selectRepairReport(execute,async()=>{}),/lista de informes cambió/);
  assert.equal(fixture.selections,0);
  await assert.rejects(selectRepairReport(async parameters=>parameters.operation==='read'
    ?{ok:true,page:{start:1,end:1,total:2},signature:'one',matches:0}
    :{ok:false,reason:'pager'},async()=>{}),/recorrer de forma segura/);
});
