const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs'),os=require('node:os'),path=require('node:path'),vm=require('node:vm');
const {createApp}=require('../app');

test('material order UI keeps all cards and supports exact before/after and first/last movement',()=>{
  const source=fs.readFileSync(path.join(__dirname,'../public/materials_admin.js'),'utf8');
  const view=fs.readFileSync(path.join(__dirname,'../views/materials_admin.ejs'),'utf8');
  assert.doesNotThrow(()=>new vm.Script(source));
  for(const id of ['order-edit','order-save','order-cancel'])assert.match(view,new RegExp('id="'+id+'"'));
  assert.match(source,/dragstart/);assert.match(source,/dragover/);assert.match(source,/addEventListener\('drop'/);
  assert.match(source,/if\(orderDraft\)return;/);
  const move=vm.runInNewContext(source.slice(source.indexOf('function moveOrderCode('),source.indexOf('function updateOrderControls('))+'\nmoveOrderCode');
  const input=['A','B','C','D'];
  assert.deepEqual(Array.from(move(input,'C',null)),['C','A','B','D']);
  assert.deepEqual(Array.from(move(input,'A',undefined)),['B','C','D','A']);
  assert.deepEqual(Array.from(move(input,'A','C',true)),['B','C','A','D']);
  assert.deepEqual(Array.from(move(input,'D','B')),['A','D','B','C']);
  assert.deepEqual(Array.from(move(input,'A','X')),input);
  assert.deepEqual(Array.from(move(input,'A','A')),input);
  assert.deepEqual(input,['A','B','C','D']);
});

test('material ordering persists only the order to GitHub, rejects stale and invalid changes, and keeps kiosk data intact',async()=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'homself-order-'));
  const catalogPath=path.join(dir,'catalog.json');
  const fixture={managers:['TEST'],manager_settings:{TEST:{visible:true}},materials:[
    {material_code:'A',material_name:'First',material_unit:1,visible:true},
    {material_code:'B',material_name:'Hidden',material_unit:2,visible:false},
    {material_code:'C',material_name:'Third',material_unit:3,visible:true,display_name:'Display',custom:'preserve'}
  ],future_field:{safe:true}};
  let remote=structuredClone(fixture),remoteSha=1,fail=false,writes=0,conflictOnce=false;
  fs.writeFileSync(catalogPath,JSON.stringify(fixture));
  const originalFetch=global.fetch;
  global.fetch=async(url,options={})=>{
    if(!String(url).startsWith('https://api.github.com/repos/mk-1100111/HOMSelf-data/contents/config/catalog.json'))return originalFetch(url,options);
    if(options.method==='PUT'){
      if(fail)return new Response('Unavailable',{status:503});
      const body=JSON.parse(options.body);
      if(conflictOnce){conflictOnce=false;remote.materials[0].display_name='Externally edited';remoteSha++;return new Response('Conflict',{status:409});}
      assert.equal(body.sha,String(remoteSha));
      remote=JSON.parse(Buffer.from(body.content,'base64').toString());remoteSha++;writes++;
      return Response.json({commit:{sha:'order-commit-'+writes}});
    }
    return Response.json({encoding:'base64',content:Buffer.from(JSON.stringify(remote)).toString('base64'),sha:String(remoteSha)});
  };
  const cfg={DB_PATH:path.join(dir,'db.sqlite'),CATALOG_PATH:catalogPath,ADMIN_TOKEN:'1234',KIOSK_TOKEN:'5678',WORKER_TOKEN:'w'.repeat(40),HOMSELF_CATALOG_GITHUB_TOKEN:'test-token'};
  const {app,store}=createApp(cfg);const server=app.listen(0,'127.0.0.1');
  await new Promise(resolve=>server.once('listening',resolve));
  const base='http://127.0.0.1:'+server.address().port;
  const headers=token=>({Authorization:'Bearer '+token,'Content-Type':'application/json'});
  const post=(expected,desired,token=cfg.ADMIN_TOKEN)=>fetch(base+'/api/admin/material-order',{method:'POST',headers:headers(token),body:JSON.stringify({expected_order:expected,material_codes:desired})});
  const list=async(token=cfg.ADMIN_TOKEN)=>{
    const route=token===cfg.ADMIN_TOKEN?'/api/admin/catalog-management':'/api/catalog';
    const response=await fetch(base+route,{headers:headers(token)});
    assert.equal(response.status,200);return (await response.json()).materials;
  };
  const codes=items=>items.map(item=>item.material_code);
  try{
    assert.equal((await post(['A','B','C'],['C','A','B'],cfg.KIOSK_TOKEN)).status,401);
    assert.equal((await post(['A','B','C'],['A','A','C'])).status,400);
    assert.equal((await post(['A','B','C'],['A','B'])).status,400);
    assert.equal(writes,0);
    fail=true;
    assert.equal((await post(['A','B','C'],['C','A','B'])).status,503);
    assert.deepEqual(codes(await list()),['A','B','C']);
    fail=false;conflictOnce=true;
    const saved=await post(['A','B','C'],['C','A','B']);
    assert.equal(saved.status,200);assert.equal((await saved.json()).persisted,true);
    assert.equal(writes,1);
    assert.deepEqual(codes(remote.materials),['C','A','B']);
    assert.equal(remote.materials[0].custom,'preserve');
    assert.equal(remote.materials[1].display_name,'Externally edited');
    assert.deepEqual(remote.future_field,{safe:true});
    assert.deepEqual(remote.manager_settings,fixture.manager_settings);
    assert.deepEqual(codes(await list()),['C','A','B']);
    const kiosk=await list(cfg.KIOSK_TOKEN);
    assert.deepEqual(codes(kiosk),['C','A','B']);
    assert.equal(kiosk[2].visible,false);assert.equal(kiosk[2].material_unit,2);
    assert.equal((await post(['A','B','C'],['B','C','A'])).status,409);
    assert.equal(writes,1);
    assert.equal((await post(['A','B','C'],['C','A','B'])).status,200);
    assert.equal(writes,1);
    remote.materials.reverse();remoteSha++;
    assert.equal((await post(['C','A','B'],['A','B','C'])).status,409);
    assert.deepEqual(codes(await list()),['C','A','B']);
  }finally{
    global.fetch=originalFetch;
    await new Promise(resolve=>server.close(resolve));store.close();fs.rmSync(dir,{recursive:true,force:true});
  }
});
