const crypto=require('node:crypto');
const {CATALOG_FILE,writeJsonFile,writeCatalogMaterialOrder}=require('./github_data');
const {restoreRuntimeStateFromFile,createRuntimePersistence}=require('./runtime_state');

function installCatalogAdmin({app,auth,catalog,store,config}){
  const serverBootId=crypto.randomUUID();
  const originalPreview=store.preview.bind(store);
  store.preview=()=>({...originalPreview(),server_boot_id:serverBootId});

  const ensure=()=>{
    if(!catalog.manager_settings || typeof catalog.manager_settings!=='object' || Array.isArray(catalog.manager_settings)) catalog.manager_settings={};
    for(const name of catalog.managers||[]) if(!catalog.manager_settings[name]) catalog.manager_settings[name]={visible:true};
    for(const item of catalog.materials||[]) if(item.visible===undefined) item.visible=true;
  };
  ensure();

  try{
    const restored=restoreRuntimeStateFromFile(store,config.RUNTIME_STATE_PATH);
    if(restored.restored)console.log('GitHub 불출요청/승인 상태 DB 복원:',restored.requests,'요청',restored.items,'항목');
  }catch(error){
    console.error('GitHub runtime state DB 복원 실패:',error.name||'Error',error.message||String(error));
    throw error;
  }

  const runtimePersistence=createRuntimePersistence(store,config);
  const durablePost=path=>path==='/api/requests'
    ||path==='/api/admin/pause'
    ||path==='/api/admin/approve-all'
    ||path==='/api/admin/batch/start'
    ||path==='/api/admin/inventory-sync'
    ||path.startsWith('/api/admin/items/')
    ||path==='/api/worker/batch/finish'
    ||path==='/api/worker/inventory-sync'
    ||path==='/api/worker/inventory-sync/fail'
    ||/^\/api\/worker\/items\/[^/]+\/[^/]+$/.test(path);

  app.use((req,res,next)=>{
    if(req.method!=='POST'||!durablePost(req.path))return next();
    const originalJson=res.json.bind(res);
    let intercepted=false;
    res.json=body=>{
      if(intercepted)return res;
      if(res.statusCode>=400)return originalJson(body);
      intercepted=true;
      runtimePersistence.persist(req.method+' '+req.path).then(()=>originalJson(body)).catch(error=>{
        console.error('GitHub runtime state 영구 저장 실패:',error.name||'Error',error.message||String(error));
        if(!res.headersSent){
          res.status(503);
          res.set('Retry-After','2');
          originalJson({error:'요청 상태를 GitHub에 영구 저장하지 못했습니다. 같은 요청번호로 다시 시도하세요.'});
        }
      });
      return res;
    };
    next();
  });

  try{
    const count=Number((store.db.prepare('SELECT COUNT(*) AS n FROM material_stock').get()||{}).n||0);
    if(count===0 && store.setting('inventory_sync_status')!=='requested'){
      store.setSetting('inventory_sync_status','requested');
      store.setSetting('inventory_sync_request_id',crypto.randomUUID());
      store.setSetting('inventory_sync_requested_at',Date.now());
      store.setSetting('inventory_sync_completed_at','0');
      store.setSetting('inventory_sync_count','0');
      store.setSetting('inventory_sync_error','');
      console.log('재고 DB/snapshot 비어 있음: 회사 PC HOMS 자동 재동기화 요청');
    }
  }catch(error){
    console.error('재고 자동 재동기화 초기화 실패:',error.name||'Error');
  }

  const staticCatalog=()=>({
    managers:[...(catalog.managers||[])],
    manager_settings:JSON.parse(JSON.stringify(catalog.manager_settings||{})),
    materials:(catalog.materials||[]).map(item=>({
      material_code:item.material_code,
      material_name:item.material_name,
      ...(item.display_name?{display_name:item.display_name}:{}),
      material_unit:item.material_unit,
      specification:item.specification||'',
      visible:item.visible!==false,
      ...(item.image_data?{image_data:item.image_data}:{})
    }))
  });

  const adminMaterialsWithStock=()=>{
    const stockRows=new Map(store.db.prepare('SELECT * FROM material_stock').all().map(row=>[row.material_code,row]));
    const approvedAfterSync=`SELECT i.material_code,COALESCE(SUM(i.quantity),0) AS quantity FROM request_items i JOIN material_stock s ON s.material_code=i.material_code JOIN (SELECT item_id,MAX(created_at) AS approved_at FROM events WHERE event_type='approved' GROUP BY item_id) a ON a.item_id=i.id WHERE i.status IN ('approved','claimed','submitting','needs_review') AND a.approved_at>s.synced_at GROUP BY i.material_code`;
    const activeMap=new Map(store.db.prepare(approvedAfterSync).all().map(row=>[row.material_code,row.quantity]));
    const completedMap=new Map(store.db.prepare(`SELECT i.material_code,COALESCE(SUM(i.quantity),0) AS quantity FROM request_items i JOIN material_stock s ON s.material_code=i.material_code JOIN (SELECT item_id,MAX(created_at) AS approved_at FROM events WHERE event_type='approved' GROUP BY item_id) a ON a.item_id=i.id WHERE i.status='completed' AND a.approved_at>s.synced_at AND i.evidence!='rejected_batch_completed' AND i.evidence NOT LIKE 'HOMS 조회 결과%' GROUP BY i.material_code`).all().map(row=>[row.material_code,row.quantity]));
    return (catalog.materials||[]).map(material=>{
      const stock=stockRows.get(material.material_code);
      if(!stock)return {...material,visible:material.visible!==false,available_stock:null,stock_quantity:null,specification:material.specification||''};
      const reserved=(activeMap.get(material.material_code)||0)+(completedMap.get(material.material_code)||0);
      return {...material,visible:material.visible!==false,specification:stock.specification||material.specification||'',stock_quantity:stock.stock_quantity,available_stock:Math.max(0,stock.stock_quantity-reserved),stock_synced_at:stock.synced_at};
    });
  };

  const validateImage=value=>{
    if(value===null || value==='') return null;
    if(typeof value!=='string' || value.length>800000 || !/^data:image\/(jpeg|png|webp);base64,[A-Za-z0-9+/=]+$/i.test(value)){
      const error=new Error('이미지는 JPEG/PNG/WebP 형식이며 압축 후 800KB 이하여야 합니다.');error.status=400;throw error;
    }
    return value;
  };

  const validateDisplayName=value=>{
    if(value===null || value===undefined) return '';
    if(typeof value!=='string'){const error=new Error('키오스크 표시명이 잘못됐습니다.');error.status=400;throw error;}
    const name=value.trim();
    if(name.length>80){const error=new Error('키오스크 표시명은 80자 이하여야 합니다.');error.status=400;throw error;}
    return name;
  };

  const markPending=(revision=crypto.randomUUID(),errorText='')=>{
    store.setSetting('catalog_persist_revision',revision);
    store.setSetting('catalog_persist_pending','1');
    store.setSetting('catalog_persist_requested_at',Date.now());
    store.setSetting('catalog_persist_error',String(errorText||'').slice(0,500));
    return revision;
  };
  const markComplete=(revision,commit='')=>{
    store.setSetting('catalog_persist_revision',revision);
    store.setSetting('catalog_persist_pending','0');
    store.setSetting('catalog_persist_completed_at',Date.now());
    store.setSetting('catalog_persist_error','');
    store.setSetting('catalog_persist_commit',commit||'');
  };
  const pendingState=()=>({
    pending:store.setting('catalog_persist_pending')==='1',
    revision:store.setting('catalog_persist_revision')||'',
    requested_at:Number(store.setting('catalog_persist_requested_at')||0),
    completed_at:Number(store.setting('catalog_persist_completed_at')||0),
    commit:store.setting('catalog_persist_commit')||'',
    error:store.setting('catalog_persist_error')||''
  });

  let catalogWriteBusy=false;
  const orderOf=()=>catalog.materials.map(item=>item.material_code);
  const sameOrder=(a,b)=>a.length===b.length&&a.every((code,i)=>code===b[i]);
  const conflict=message=>Object.assign(new Error(message),{status:409});

  app.post('/api/admin/material-order',auth('ADMIN'),async(req,res,next)=>{
    if(catalogWriteBusy)return next(conflict('다른 카탈로그 저장 중입니다. 잠시 후 다시 시도하세요.'));
    catalogWriteBusy=true;
    try{
      ensure();
      if(pendingState().pending)throw conflict('기존 카탈로그의 GitHub 영구 저장이 완료된 후 순서를 저장하세요.');
      const {expected_order:expected,material_codes:desired}=req.body||{};
      const current=orderOf();
      if(!Array.isArray(expected)||!Array.isArray(desired)||desired.length!==current.length||
        desired.some(code=>typeof code!=='string')||new Set(desired).size!==desired.length||
        !desired.every(code=>current.includes(code))){
        throw Object.assign(new Error('전체 부자재 상품코드를 중복 없이 전달해야 합니다.'),{status:400});
      }
      if(!sameOrder(current,expected)&&!sameOrder(current,desired))throw conflict('다른 작업으로 부자재 목록 또는 순서가 변경되었습니다. 편집을 취소하고 다시 열어 주세요.');
      if(sameOrder(current,desired))return res.json({ok:true,persisted:true,material_codes:current,persistence:pendingState()});
      const commit=await writeCatalogMaterialOrder(config,expected,desired);
      const byCode=new Map(catalog.materials.map(item=>[item.material_code,item]));
      const desiredCodes=new Set(desired);
      // New inventory items added during the GitHub request remain appended.
      const extra=catalog.materials.filter(item=>!desiredCodes.has(item.material_code));
      catalog.materials.splice(0,catalog.materials.length,...desired.map(code=>byCode.get(code)),...extra);
      const revision=crypto.randomUUID();
      store.setSetting('catalog_persist_requested_at',Date.now());
      markComplete(revision,commit);
      res.json({ok:true,persisted:true,commit,material_codes:orderOf(),persistence:pendingState()});
    }catch(error){if(!error.status)error.status=503;next(error);}
    finally{catalogWriteBusy=false;}
  });

  app.get('/api/admin/catalog-management',auth('ADMIN'),(req,res)=>{
    ensure();
    res.json({
      managers:(catalog.managers||[]).map(name=>({name,...(catalog.manager_settings[name]||{visible:true}),visible:(catalog.manager_settings[name]||{}).visible!==false})),
      materials:adminMaterialsWithStock(),
      persistence:pendingState()
    });
  });

  app.post('/api/admin/catalog-management',auth('ADMIN'),async(req,res,next)=>{
    if(catalogWriteBusy)return next(conflict('다른 카탈로그 저장 중입니다. 잠시 후 다시 시도하세요.'));
    catalogWriteBusy=true;
    try{
      ensure();
      const type=req.body&&req.body.type;
      const key=String(req.body&&req.body.key||'').trim();
      const patch=req.body&&req.body.patch||{};
      if(type==='manager'){
        if(!(catalog.managers||[]).includes(key)){const e=new Error('매니저를 찾을 수 없습니다.');e.status=404;throw e;}
        const target=catalog.manager_settings[key]||(catalog.manager_settings[key]={visible:true});
        if('visible' in patch){if(typeof patch.visible!=='boolean'){const e=new Error('노출값이 잘못됐습니다.');e.status=400;throw e;}target.visible=patch.visible;}
        if('image_data' in patch){const image=validateImage(patch.image_data);if(image)target.image_data=image;else delete target.image_data;}
      }else if(type==='material'){
        const target=(catalog.materials||[]).find(item=>item.material_code===key);
        if(!target){const e=new Error('부자재를 찾을 수 없습니다.');e.status=404;throw e;}
        if('visible' in patch){if(typeof patch.visible!=='boolean'){const e=new Error('노출값이 잘못됐습니다.');e.status=400;throw e;}target.visible=patch.visible;}
        if('display_name' in patch){const name=validateDisplayName(patch.display_name);if(name)target.display_name=name;else delete target.display_name;}
        if('material_unit' in patch){const unit=Number(patch.material_unit);if(!Number.isSafeInteger(unit)||unit<1||unit>100000){const e=new Error('불출단위는 1~100000 정수여야 합니다.');e.status=400;throw e;}target.material_unit=unit;}
        if('image_data' in patch){const image=validateImage(patch.image_data);if(image)target.image_data=image;else delete target.image_data;}
      }else{const e=new Error('관리 대상이 잘못됐습니다.');e.status=400;throw e;}

      const revision=crypto.randomUUID();
      store.setSetting('catalog_persist_revision',revision);
      store.setSetting('catalog_persist_requested_at',Date.now());
      let commit='';
      try{
        commit=await writeJsonFile(config,CATALOG_FILE,staticCatalog(),'Update HOMSelf admin catalog settings');
        markComplete(revision,commit);
        console.log('Render catalog GitHub 영구 저장 완료:',commit||'(commit 확인 불가)');
      }catch(error){
        markPending(revision,error.message||String(error));
        console.error('Render catalog GitHub 직접 저장 실패 - Worker fallback 대기:',error.name||'Error',error.message||String(error));
      }
      res.json({ok:true,revision,persisted:!pendingState().pending,commit,persistence:pendingState()});
    }catch(error){next(error);}
    finally{catalogWriteBusy=false;}
  });

  app.get('/api/worker/catalog-persist',auth('WORKER'),(req,res)=>{
    const state=pendingState();
    res.json({...state,catalog:state.pending?staticCatalog():null});
  });
  app.post('/api/worker/catalog-persist/complete',auth('WORKER'),(req,res)=>{
    const revision=String(req.body&&req.body.revision||'');
    if(store.setting('catalog_persist_revision')!==revision){const e=new Error('catalog 저장 요청이 이미 변경됐습니다.');e.status=409;throw e;}
    markComplete(revision,store.setting('catalog_persist_commit')||'worker');
    res.json({ok:true,...pendingState()});
  });

  app.post('/api/worker/catalog-sync',auth('WORKER'),(req,res)=>{
    const legacy=req.body&&req.body.materials;
    const incoming=req.body&&req.body.catalog;
    if(!incoming && Array.isArray(legacy)){
      const byCode=new Map(catalog.materials.map(item=>[item.material_code,item]));
      let count=0;
      for(const row of legacy){
        if(!row || typeof row.material_code!=='string' || typeof row.material_name!=='string') continue;
        let target=byCode.get(row.material_code);
        if(!target){target={material_code:row.material_code,material_name:row.material_name,material_unit:1,visible:true};catalog.materials.push(target);byCode.set(row.material_code,target);}
        target.material_name=row.material_name;
        if(typeof row.display_name==='string'&&row.display_name.trim()) target.display_name=row.display_name.trim();
        if(Number.isSafeInteger(row.material_unit)&&row.material_unit>0) target.material_unit=row.material_unit;
        if(typeof row.specification==='string') target.specification=row.specification;
        count++;
      }
      ensure();return res.json({ok:true,count});
    }
    if(!incoming || !Array.isArray(incoming.managers) || !Array.isArray(incoming.materials)){const e=new Error('영구 catalog 형식이 잘못됐습니다.');e.status=400;throw e;}
    for(const name of incoming.managers){if(typeof name==='string' && name.trim() && !catalog.managers.includes(name.trim())) catalog.managers.push(name.trim());}
    if(incoming.manager_settings && typeof incoming.manager_settings==='object'){
      for(const [name,value] of Object.entries(incoming.manager_settings)){
        if(!catalog.managers.includes(name) || !value || typeof value!=='object') continue;
        catalog.manager_settings[name]={visible:value.visible!==false,...(typeof value.image_data==='string'&&value.image_data?{image_data:value.image_data}:{})};
      }
    }
    const byCode=new Map(catalog.materials.map(item=>[item.material_code,item]));
    for(const row of incoming.materials){
      if(!row || typeof row.material_code!=='string' || typeof row.material_name!=='string') continue;
      let target=byCode.get(row.material_code);
      if(!target){target={material_code:row.material_code,material_name:row.material_name,material_unit:1,visible:true};catalog.materials.push(target);byCode.set(row.material_code,target);}
      target.material_name=row.material_name;
      if(typeof row.display_name==='string'&&row.display_name.trim()) target.display_name=row.display_name.trim(); else delete target.display_name;
      if(Number.isSafeInteger(row.material_unit)&&row.material_unit>0) target.material_unit=row.material_unit;
      if(typeof row.specification==='string') target.specification=row.specification; else delete target.specification;
      target.visible=row.visible!==false;
      if(typeof row.image_data==='string'&&row.image_data) target.image_data=row.image_data; else delete target.image_data;
    }
    ensure();res.json({ok:true,managers:catalog.managers.length,materials:catalog.materials.length});
  });
}

module.exports=installCatalogAdmin;
