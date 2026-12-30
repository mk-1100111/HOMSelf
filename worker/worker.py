"""Approval-driven batch worker. Approved items wait until the admin starts a release batch."""
import argparse
import json
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from common import ROOT, API, config, ConnectionFailure, HTTPFailure

KEEPALIVE_SECONDS=5*60
RENDER_PING_SECONDS=5*60

def run_render_ping(api, stopped):
    """Read-only keepalive; runs only for the lifetime of a continuous live worker."""
    while not stopped.is_set():
        try:
            api.ping()
            print('Render ping OK',flush=True)
        except Exception as error:
            # Do not expose request credentials or interfere with the work loop.
            print('Render ping 실패:',type(error).__name__,flush=True)
        if stopped.wait(RENDER_PING_SECONDS):
            break

class Journal:
    def __init__(self,file):
        self.db=sqlite3.connect(file)
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS attempts(item_id TEXT PRIMARY KEY, attempt_id TEXT, phase TEXT, updated_at TEXT)')
        self.db.execute('CREATE TABLE IF NOT EXISTS receipts(transaction_id TEXT PRIMARY KEY, item_id TEXT UNIQUE, evidence TEXT)')
        self.db.commit()
    def record(self,item,phase):
        self.db.execute('INSERT INTO attempts VALUES(?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET attempt_id=excluded.attempt_id, phase=excluded.phase, updated_at=excluded.updated_at',(item['id'],item['attempt_id'],phase,datetime.now(timezone.utc).isoformat()));self.db.commit()
    def exists(self,item):return self.db.execute("SELECT phase FROM attempts WHERE item_id=? AND phase!='cleared_manual'",(item['id'],)).fetchone()
    def active_record(self,item):
        row=self.db.execute("SELECT attempt_id,phase,updated_at FROM attempts WHERE item_id=? AND phase!='cleared_manual'",(item['id'],)).fetchone()
        return {'attempt_id':row[0],'phase':row[1],'updated_at':row[2]} if row else None
    def clear_after_confirmed_not_submitted(self,item,reconcile_state):
        record=self.active_record(item)
        if not record:return False
        confirmed_at=reconcile_state.get('confirmed_not_submitted_at') if isinstance(reconcile_state,dict) else 0
        if not isinstance(confirmed_at,(int,float)) or confirmed_at<=0:return False
        try:local_at=datetime.fromisoformat(record['updated_at']).timestamp()*1000
        except Exception:return False
        if confirmed_at<=local_at:return False
        self.db.execute("UPDATE attempts SET phase='cleared_manual',updated_at=? WHERE item_id=?",(datetime.now(timezone.utc).isoformat(),item['id']))
        self.db.commit()
        return True
    def save_proof(self,item,proof):self.db.execute('INSERT INTO receipts VALUES(?,?,?)',(proof['transaction_id'],item['id'],json.dumps(proof,ensure_ascii=False)));self.db.commit()

def execute_item(api,adapter,journal,item):
    from homs_adapter import MissingStockResult
    route='items/'+item['id']+'/'
    def update(action,note='',proof=None):return api.post(route+action,{'attempt_id':item['attempt_id'],'note':note,'proof':proof})
    if journal.exists(item):
        reconcile_state={}
        try:reconcile_state=api.get(route+'reconcile')
        except Exception:pass
        if journal.clear_after_confirmed_not_submitted(item,reconcile_state):
            print('관리자 미불출 확인 기록 검증 완료 - 이전 로컬 차단을 해제하고 새 승인건을 처리합니다:',item['manager_name'],item['material_code'],item['quantity'],flush=True)
        else:
            update('review','동일 항목의 회사 PC 처리 기록이 이미 있습니다. 관리자 미불출 확인 기록 없이 재불출할 수 없습니다.')
            raise RuntimeError('로컬 기록이 있는 항목입니다. 관리자에서 HOMS 미불출 확인 후 다시 승인하세요.')
    journal.record(item,'claimed');stage='prepare'
    try:
        adapter.prepare(item);adapter.verify(item);stage='begin';journal.record(item,'begin_requested');update('begin');journal.record(item,'submitting');stage='submit';result=adapter.submit_once(item);journal.record(item,'ui_confirmed');stage='complete'
        note=json.dumps({'source':result.get('source','homs-ui-return'),'manager_name':item['manager_name'],'material_code':item['material_code'],'quantity':item['quantity'],'confirmed_at':datetime.now(timezone.utc).isoformat()},ensure_ascii=False,separators=(',',':'))
        update('complete',note=note);journal.record(item,'completed');print('자동 불출 완료:',item['id'],item['manager_name'],item['material_code'],item['quantity'],flush=True)
        try:adapter.show_admin(refresh=False)
        except Exception:pass
    except MissingStockResult:
        note='HOMS 조회 결과 체크박스 없음 - 미불출 스킵: '+item['material_code'];update('skip_missing_result',note);journal.record(item,'skipped_missing_result');print('조회 결과 없음 - 건너뜀:',item['manager_name'],item['material_code'],item['quantity'],flush=True)
        try:adapter.show_admin(refresh=False)
        except Exception:pass
        return
    except BaseException as error:
        journal.record(item,'needs_review');note=f'자동 처리 중단: {stage} / {type(error).__name__}. HOMS 실제 불출내역 대조 필요.'
        try:update('review',note)
        except Exception:pass
        try:adapter.show_admin(refresh=False)
        except Exception:pass
        raise

def recover_interrupted(api):
    state=api.get('preview');blocked=state.get('blocked') or {}
    if blocked.get('status') not in ('claimed','submitting'):return 0
    item=api.get('items/'+blocked['id']);attempt=item.get('attempt_id')
    if not attempt:return 0
    api.post('items/'+item['id']+'/review',{'attempt_id':attempt,'note':'Worker 재실행 감지 - 이전 처리 건 자동 확인 필요 전환'})
    print('이전 중단 건을 확인 필요로 전환:',item['manager_name'],item['material_code'],item['quantity'],flush=True);return 1

def restore_catalog(api,cfg):
    try:
        from catalog_persistence import restore_persistent_catalog
        restore_persistent_catalog(api,cfg);return True
    except Exception as error:
        print('GitHub 영구 부자재 catalog 복원 실패:',type(error).__name__,str(error),flush=True)
        print('재고/불출 기능은 계속 동작하지만 신규 부자재 영구 보존에는 HOMSELF_BACKUP_GITHUB_TOKEN이 필요합니다.',flush=True);return False

def execute_catalog_persist(api,cfg):
    state=api.get('catalog-persist')
    if not state.get('pending'):return False
    revision=state.get('revision');catalog=state.get('catalog')
    if not revision or not catalog:raise RuntimeError('관리자 catalog 저장 요청 데이터가 없습니다.')
    from catalog_persistence import persist_admin_catalog
    commit=persist_admin_catalog(cfg,catalog);api.post('catalog-persist/complete',{'revision':revision});print('관리자 catalog GitHub 영구 저장 완료:',commit,flush=True);return True

def execute_inventory_sync(api,adapter,sync_state,cfg):
    request_id=sync_state.get('request_id')
    if not request_id:raise RuntimeError('재고 동기화 요청번호가 없습니다.')
    print('재고 동기화 시작: HOMS 전체 / 90개씩보기',flush=True)
    try:
        rows=adapter.sync_inventory()
        try:
            from catalog_persistence import persist_inventory_catalog, push_catalog_to_server
            catalog,added=persist_inventory_catalog(cfg,rows);push_catalog_to_server(api,catalog)
            if added:print('신규 부자재 영구 catalog 반영 완료:',len(added),'건',flush=True)
        except Exception as persistence_error:
            print('부자재 GitHub 영구 저장 실패:',type(persistence_error).__name__,str(persistence_error),flush=True);print('재고 동기화는 계속 진행합니다. HOMSELF_BACKUP_GITHUB_TOKEN 설정을 확인하세요.',flush=True)
        result=api.post('inventory-sync',{'request_id':request_id,'items':rows});print('재고 동기화 완료:',result.get('count',len(rows)),'건',flush=True)
    except BaseException as error:
        try:api.post('inventory-sync/fail',{'request_id':request_id,'error':f'{type(error).__name__}: {error}'})
        except Exception:pass
        print('재고 동기화 실패:',type(error).__name__,str(error),flush=True)
    finally:
        try:adapter.show_admin(refresh=False)
        except Exception:pass

def run_loop(api,adapter,journal,cfg=None,poll_seconds=5,once=False,sleep=time.sleep,stop=lambda:False):
    cfg=cfg or {}
    previous=None;last_keepalive=time.monotonic();last_server_boot_id=None;pending_server_restore=False;last_restore_attempt=0.0;session_error=None
    last_heartbeat_at=None
    while not stop():
        try:
            # Refresh Worker presence once per minute, not on every poll.
            heartbeat_now=time.monotonic()
            if last_heartbeat_at is None or heartbeat_now-last_heartbeat_at>=60:
                api.post('heartbeat',{'mode':'live'})
                last_heartbeat_at=heartbeat_now
            state=api.get('preview')
        except HTTPFailure as error:
            if error.status in (401,403):raise
            print('대기 중 서버 응답 오류. 불출 없이 연결을 재확인합니다:',type(error).__name__,str(error),flush=True)
            if once:raise
            sleep(max(20,min(60,poll_seconds*4)));continue
        except (ConnectionFailure,TimeoutError,OSError) as error:
            print('대기 중 서버 연결 끊김. 불출 없이 연결을 재확인합니다:',type(error).__name__,str(error),flush=True)
            if once:raise
            sleep(max(20,min(60,poll_seconds*4)));continue
        if state.get('worker_protocol')!=3:raise RuntimeError('서버/회사 PC 코드 버전이 맞지 않습니다. 최신 worker를 다시 받아주세요.')

        server_boot_id=state.get('server_boot_id')
        if server_boot_id:
            if last_server_boot_id is None:last_server_boot_id=server_boot_id
            elif server_boot_id!=last_server_boot_id:
                last_server_boot_id=server_boot_id;pending_server_restore=True;last_restore_attempt=0.0;print('Render 서버 재시작 감지: GitHub 영구 catalog 자동 복원 대기',flush=True)

        sync_state=state.get('inventory_sync') or {}
        if sync_state.get('status')=='requested' and not state.get('batch_active') and not state.get('blocked'):mode='재고 동기화 요청 처리 중'
        elif state.get('blocked'):mode='다른 처리기 작업 중'
        elif state.get('batch_active'):mode='일괄 불출 진행 중 / 남은 '+str(state.get('batch_remaining',0))+'건'
        else:mode='승인 누적 대기 / 관리자 불출 시작 대기'
        if mode!=previous:print(mode,flush=True);previous=mode

        now=time.monotonic();idle=not state.get('batch_active') and not state.get('blocked') and sync_state.get('status')!='requested'
        if pending_server_restore and idle and now-last_restore_attempt>=60:
            last_restore_attempt=now
            if restore_catalog(api,cfg):
                pending_server_restore=False;print('Render 재시작 후 GitHub 영구 catalog 자동 복원 완료',flush=True);previous=None
                if once:return
                sleep(poll_seconds);continue
            print('GitHub catalog 자동 복원 재시도는 60초 후 진행합니다.',flush=True)

        if idle:
            try:
                if execute_catalog_persist(api,cfg):
                    previous=None
                    if once:return
                    sleep(poll_seconds);continue
            except Exception as error:print('관리자 catalog GitHub 영구 저장 실패:',type(error).__name__,str(error),flush=True)

        if sync_state.get('status')=='requested' and not state.get('batch_active') and not state.get('blocked'):
            execute_inventory_sync(api,adapter,sync_state,cfg);previous=None
            if once:return
            sleep(poll_seconds);continue

        now=time.monotonic()
        if idle and now-last_keepalive>=KEEPALIVE_SECONDS:
            try:
                adapter.keep_alive()
                print('HOMS 세션 유지 확인 완료',flush=True)
            except Exception as error:
                print('HOMS 세션 유지 확인 실패:',str(error),flush=True)
                print('HOMS 로그인이 만료되었다면 HOMS 탭에서 직접 다시 로그인하세요.',flush=True)
            finally:last_keepalive=now

        if state.get('batch_active') and not state.get('blocked') and state['items']:
            try:
                adapter.ensure_session()
                if session_error is not None:
                    print('HOMS 재고조회 화면 자동복구 완료. 남은 승인건 처리를 재개합니다.',flush=True)
                    session_error=None;previous=None
            except Exception as error:
                current=f'{type(error).__name__}: {error}'
                if current!=session_error:
                    print('HOMS 자동복구 대기:',str(error),flush=True)
                    print('HOMS 탭에서 로그인이 필요하면 로그인만 완료하세요. 재고조회 화면은 워커가 자동으로 다시 확인하고 불출을 재개합니다.',flush=True)
                    session_error=current
                if once:raise
                sleep(max(5,poll_seconds));continue
            try:
                item=api.post('claim',{})['item']
            except HTTPFailure as error:
                if error.status==409:
                    item=None
                elif error.status in (401,403):
                    raise
                else:
                    print('불출 항목 점유 요청 실패 - 워커는 계속 대기합니다:',type(error).__name__,str(error),flush=True)
                    if once:raise
                    sleep(max(5,poll_seconds));continue
            except (ConnectionFailure,TimeoutError,OSError) as error:
                print('불출 항목 점유 응답을 확인할 수 없습니다. 재불출하지 않고 서버 상태를 다시 확인합니다:',type(error).__name__,str(error),flush=True)
                if once:raise
                sleep(max(5,poll_seconds));continue
            if item:
                print('자동 처리 시작:',item['manager_name'],item['material_code'],item['quantity'],flush=True)
                try:
                    execute_item(api,adapter,journal,item)
                except Exception as error:
                    print('자동 처리 보류 - 워커는 종료하지 않습니다:',type(error).__name__,str(error),flush=True)
                    print('해당 항목은 확인 필요 상태로 유지합니다. HOMS/관리자 내역을 대조한 뒤 처리 상태를 정리하세요.',flush=True)
                    previous=None
                    if once:raise
                    sleep(max(5,poll_seconds));continue
                previous=None
        elif state.get('batch_active') and not state.get('blocked') and not state['items'] and state.get('batch_remaining',0)==0:
            try:
                api.post('batch/finish',{})
            except HTTPFailure as error:
                if error.status in (401,403):raise
                print('일괄 불출 완료 처리 서버 응답 실패 - 워커는 계속 상태를 확인합니다:',type(error).__name__,str(error),flush=True)
                if once:raise
                sleep(max(5,poll_seconds));continue
            except (ConnectionFailure,TimeoutError,OSError) as error:
                print('일괄 불출 완료 처리 연결 실패 - 워커는 계속 상태를 확인합니다:',type(error).__name__,str(error),flush=True)
                if once:raise
                sleep(max(5,poll_seconds));continue
            print('일괄 불출 완료. 이후 승인 건은 다음 불출 시작까지 대기합니다.',flush=True)
            try:adapter.show_admin(refresh=False)
            except Exception:pass
            previous=None
        if once:return
        # Idle state uses slower polling; active releases stay responsive.
        sleep(max(20,poll_seconds) if idle else (max(10,poll_seconds) if state.get('blocked') else poll_seconds))

def run_supervised_loop(api,adapter,journal,cfg,poll_seconds=5,once=False,sleep=time.sleep,stop=lambda:False):
    """Keep the live Chrome/HOMS session alive across unexpected monitor-loop errors."""
    while not stop():
        try:
            return run_loop(api,adapter,journal,cfg,poll_seconds,once=once,sleep=sleep,stop=stop)
        except KeyboardInterrupt:
            raise
        except Exception as error:
            if once:
                raise
            message=str(error)
            if '서버/회사 PC 코드 버전이 맞지 않습니다.' in message:
                raise
            print('감시 루프 오류 자동복구 대기 - Chrome/HOMS 세션은 유지합니다:',type(error).__name__,message,flush=True)
            print('불출은 임의 재시도하지 않고 서버 상태부터 다시 확인합니다.',flush=True)
            sleep(max(5,poll_seconds))

def reconcile(api,item_id,journal):
    item=api.get('items/'+item_id)
    if item['status']!='pending' or item['attempt_id'] is not None or len(item['evidence'])<10:raise RuntimeError('관리자 화면에서 미불출 수동 판정을 먼저 완료해야 합니다.')
    if journal.db.execute('SELECT 1 FROM receipts WHERE item_id=?',(item_id,)).fetchone():raise RuntimeError('이 항목에는 기존 검증 거래 기록이 있습니다. 재불출하지 마세요.')
    if input('모든 처리기를 종료하고 HOMS 미불출을 확인했으면 항목 번호를 입력하세요: ').strip()!=item_id:raise RuntimeError('취소했습니다.')
    journal.record(item,'cleared_manual');print('로컬 차단 해제. 관리자 재승인 후 새 시도로 처리할 수 있습니다.')

def main():
    parser=argparse.ArgumentParser(description='HOMSelf — 기본은 연결 점검, --live는 관리자 일괄 불출 배치를 감시');parser.add_argument('--live',action='store_true',help='관리자가 시작한 일괄 불출 배치를 계속 감시');parser.add_argument('--once',action='store_true',help='--live와 함께 사용하면 감시 1회 후 종료');parser.add_argument('--reconcile',metavar='ITEM_ID',help='관리자 미불출 판정 이후 로컬 차단 해제');args=parser.parse_args();cfg=config();api=API(cfg);interval=cfg.get('poll_seconds',5)
    if type(interval) not in (int,float) or not 2<=interval<=60:raise RuntimeError('poll_seconds는 2~60초여야 합니다.')
    if args.reconcile and (args.live or args.once):raise RuntimeError('--reconcile은 다른 실행 모드와 함께 사용할 수 없습니다.')
    if args.once and not args.live:raise RuntimeError('--once는 --live와 함께 사용하세요.')
    if not args.live and not args.reconcile:
        api.post('heartbeat',{'mode':'check'});state=api.get('preview');print(json.dumps(state,ensure_ascii=False,indent=2));print('비불출 점검 완료. HOMS 접속/불출/요청 점유 없음.');return
    runtime=ROOT/'runtime';runtime.mkdir(exist_ok=True)
    with (runtime/'worker.lock').open('a+b') as lock:
        lock.seek(0);lock.write(b'0');lock.flush();lock.seek(0)
        if os.name=='nt':
            import msvcrt;msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl;fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        journal=Journal(runtime/'journal.sqlite');adapter=None;ping_stopped=threading.Event();ping_thread=None
        try:
            if args.reconcile:reconcile(api,args.reconcile,journal);return
            from homs_adapter import HomsAdapter
            profile=json.loads((ROOT/cfg['selectors_file']).read_text(encoding='utf-8-sig'));admin_url=cfg['server_url'].rstrip('/')+'/admin/releases';adapter=HomsAdapter(profile,admin_url=admin_url,profile_dir=runtime/'chrome_profile')
            if not args.once:
                ping_thread=threading.Thread(target=run_render_ping,args=(api,ping_stopped),name='render-ping',daemon=True)
                ping_thread.start()
            recover_interrupted(api);restore_catalog(api,cfg)
            print('일괄 불출/재고 동기화 감시 시작. 종료: Ctrl+C',flush=True);print('HOMS 세션은 유휴 상태에서 5분마다 확인합니다. Render ping은 상시 워커 실행 중에만 5분마다 전송합니다.',flush=True);print('사용 순서: HOMS 로그인 -> 관리자 승인/재고 동기화 -> 회사 PC 자동 처리',flush=True);run_supervised_loop(api,adapter,journal,cfg,interval,once=args.once)
        finally:
            ping_stopped.set()
            if ping_thread:ping_thread.join(timeout=1)
            journal.db.close()
            if adapter:adapter.close()

if __name__=='__main__':
    try:main()
    except (Exception,KeyboardInterrupt) as error:
        print('중단:',str(error) if not isinstance(error,KeyboardInterrupt) else '사용자 중단',flush=True);print('처리 중인 항목은 관리자 화면과 HOMS 내역을 대조하세요. journal.sqlite를 삭제하지 마세요.');sys.exit(1)
