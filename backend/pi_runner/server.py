"""Long-lived real Pi 1.3.0 RPC, outside Django and outside the sandbox.

The Docker socket is used by this unprivileged broker only. No host bind mount,
business credential, gateway secret, socket or host executable enters Pi.
"""
import argparse
import base64
import hashlib
import hmac
import os
from pathlib import Path
import queue
import re
import signal
import sqlite3
import stat
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .protocol import (HEALTH_PATH, IDENTITY, MAX_RECORD, MAX_REQUEST, MAX_RESPONSE, PATH, PORT,
                       decode, encode, signature, validate_command, validate_manifest, workspace_key)


def private(path, directory=False):
    path = Path(path)
    info = path.lstat()
    if (not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            or info.st_uid != os.getuid() or info.st_mode & 0o077 or (not directory and info.st_nlink != 1)):
        raise ValueError("private_owned_path_required")
    return path


_DROP=object()
_PRIVATE_KEYS={'capability','thinking','thinkingsignature','reasoning_content','providerframe','base64','contentbase64'}


def public_value(value):
    """Preserve public text/tool bytes, never copy private provider state to audit."""
    if isinstance(value,list):
        return [safe for item in value if (safe:=public_value(item)) is not _DROP]
    if isinstance(value,dict):
        kind=value.get('type','')
        if isinstance(kind,str) and (kind=='thinking' or kind.startswith('thinking_')):return _DROP
        result={}
        for key,item in value.items():
            if key.lower() in _PRIVATE_KEYS:continue
            safe=public_value(item)
            if safe is not _DROP:result[key]=safe
        return result
    return value


def public_event(value):
    safe=public_value(value)
    return {'type':'private_event_omitted'} if safe is _DROP else safe


def safe_receipt(value):
    result=public_event(value)
    if 'pendingGatewayRequests' in result:result['pendingGatewayRequests']=[]
    if 'events' in result:result['events']=[public_event(event) for event in result['events']]
    if isinstance(result.get('files'),list):
        result['files']=[{k:v for k,v in file.items() if k!='base64'} for file in result['files']]
    return result


class Ledger:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute('PRAGMA secure_delete=ON')
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS nonce (id TEXT PRIMARY KEY,stamp INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS commands (operation TEXT,command TEXT,digest TEXT,status TEXT,result BLOB,PRIMARY KEY(operation,command));
          CREATE TABLE IF NOT EXISTS events (workspace TEXT,event_seq INTEGER,operation TEXT,record BLOB,PRIMARY KEY(workspace,event_seq));
          CREATE TABLE IF NOT EXISTS sessions (workspace TEXT PRIMARY KEY,identity BLOB,container TEXT,volume TEXT,status TEXT,seq INTEGER);
          CREATE TABLE IF NOT EXISTS gateway (operation TEXT,request TEXT,digest TEXT,status TEXT,PRIMARY KEY(operation,request));
          CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY,value TEXT);
        """)
        if 'container_id' not in {row[1] for row in self.db.execute('PRAGMA table_info(sessions)')}:
            self.db.execute('ALTER TABLE sessions ADD COLUMN container_id TEXT')
        if 'image' not in {row[1] for row in self.db.execute('PRAGMA table_info(sessions)')}:
            self.db.execute('ALTER TABLE sessions ADD COLUMN image TEXT')
        if 'workspace' not in {row[1] for row in self.db.execute('PRAGMA table_info(commands)')}:
            self.db.execute('ALTER TABLE commands ADD COLUMN workspace TEXT')
        # A broker crash cannot be interpreted as no effect or automatic retry.
        self.db.execute("UPDATE commands SET status='unknown' WHERE status='dispatching'")
        self.db.execute("UPDATE gateway SET status='unknown' WHERE status='dispatching'")
        self.db.execute("UPDATE sessions SET status='unknown' WHERE status IN ('creating','updating','freezing','reclaiming','dispatching','accepted','running','settling','unknown')")
        self.db.commit()
        if self.db.execute("SELECT value FROM metadata WHERE key='audit_redaction'").fetchone()!=('1',):
            with self.db:
                for operation,command,raw in self.db.execute('SELECT operation,command,result FROM commands WHERE result IS NOT NULL').fetchall():
                    self.db.execute('UPDATE commands SET result=? WHERE operation=? AND command=?',(encode(safe_receipt(decode(raw))),operation,command))
                for workspace,seq,raw in self.db.execute('SELECT workspace,event_seq,record FROM events').fetchall():
                    self.db.execute('UPDATE events SET record=? WHERE workspace=? AND event_seq=?',(encode(public_event(decode(raw))),workspace,seq))
                self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('audit_redaction','1')")
            self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            self.db.execute('VACUUM')
            self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')

    def nonce(self, nonce, stamp):
        if not re.fullmatch(r"[a-f0-9]{32}", nonce) or not re.fullmatch(r"[0-9]{10}", stamp) or abs(time.time()-int(stamp)) > 60:
            raise ValueError("invalid_request_identity")
        with self.lock, self.db:
            self.db.execute("DELETE FROM nonce WHERE stamp<?", (int(time.time())-120,))
            try:
                self.db.execute("INSERT INTO nonce VALUES (?,?)", (nonce, int(stamp)))
            except sqlite3.IntegrityError as error:
                raise ValueError("request_replayed") from error

    def reserve(self, job):
        digest = hashlib.sha256(encode(job)).hexdigest()
        with self.lock, self.db:
            old = self.db.execute("SELECT digest,status,result FROM commands WHERE operation=? AND command=?", (job['operationId'],job['command'])).fetchone()
            if old:
                if old[0] != digest:
                    raise ValueError("operation_payload_changed")
                if old[1] in {"unknown", "dispatching"}:
                    raise ValueError("operation_unknown")
                if old[1] == "discarded":
                    # A 'discarded' row has no cached result (result is NULL),
                    # so it is never replayed. Only dispose may be re-run from
                    # it: the narrow prewarm-dispose exception
                    # (_resolve_unknown_prewarm_dispose) marks exactly that row
                    # so the retry can run. Every other discarded row (e.g. the
                    # prewarm discard-rebuild marks residual rows, which can
                    # include an in-flight create) is refused outright so a
                    # resend never re-executes it. The conditional UPDATE flips
                    # one row to 'dispatching'; a concurrent second reserve()
                    # then sees 'dispatching' and fails closed.
                    if job['command'] != 'dispose':
                        raise ValueError("operation_discarded")
                    self.db.execute("UPDATE commands SET status='dispatching' WHERE operation=? AND command=? AND status='discarded'",
                        (job['operationId'],job['command']))
                    return None
                return decode(old[2])
            self.db.execute("INSERT INTO commands (operation,command,digest,status,workspace) VALUES (?,?,?,?,?)",
                (job['operationId'],job['command'],digest,'dispatching',workspace_key(job)))
        return None

    def finish(self, job, result, status='complete'):
        with self.lock, self.db:
            self.db.execute("UPDATE commands SET status=?,result=? WHERE operation=? AND command=?", (status,encode(safe_receipt(result)),job['operationId'],job['command']))

    def event(self, session, record, job=None):
        identity = job or session.active or session.identity
        with self.lock, self.db:
            seq = self.db.execute("SELECT COALESCE(MAX(event_seq),0)+1 FROM events WHERE workspace=?", (session.key,)).fetchone()[0]
            item = {**public_event(record), **{k:identity[k] for k in IDENTITY}, 'eventSeq':seq}
            self.db.execute("INSERT INTO events VALUES (?,?,?,?)", (session.key,seq,identity['operationId'],encode(item)))
        return item


class Session:
    def __init__(self, broker, identity, container, volume, skills):
        self.broker, self.identity, self.key = broker, {k:identity[k] for k in IDENTITY}, workspace_key(identity)
        self.container, self.volume, self.skills = container, volume, skills
        self.lock, self.write_lock = threading.RLock(), threading.Lock()
        self.metadata_lock=threading.RLock()
        self.pending, self.active, self.proc, self.gateway = {}, None, None, None
        self.phase, self.error, self.files = 'creating', None, []
        self.revoked, self.before_files = False, {}
        self.gateway_pending, self.gateway_completed = {}, {}
        self.last_seq = 0
        self.container_id=None
        self.last_activity=time.monotonic()
        self.files_collected=False;self.terminal_receipt=None;self.deadline=None
        self.settled_event_seq=None;self.prompt_response_seq=None
        self.terminals={};self.ui_pending={};self.queued_controls={};self.bash_runs={}
        self.image=broker.image
        self.local_calls={}
        self.pending_model_gateways={}
        # Task brief item 4 (backend-driven pre-warm): prewarm_in_progress is
        # a plain in-memory flag, true only while this exact Session instance
        # is being built by a prewarm=true create() call and still
        # phase=='creating' -- a concurrent normal create() for the same
        # workspace_key (the real first prompt racing the prewarm) checks it
        # to decide whether to wait on prewarm_done instead of rejecting
        # outright with session_unavailable. prewarm_done is set exactly
        # once, by the prewarm create's own thread, whether that create
        # succeeds or fails -- a waiter never blocks past that one
        # transition. Neither flag is ever persisted (workspace_values'
        # 'prewarmUnprompted', set only on success, is the durable signal
        # that survives a Runner restart; these two are only meaningful
        # while this process's own prewarm create is still in flight).
        self.prewarm_in_progress=False
        self.prewarm_done=threading.Event()
        # Per-instance so CodexSession can raise this to MAX_BRIDGE_RECORD
        # (12 MiB, matching containers/pi-agent/codex-host.mjs's own
        # codex-bridge-v1 line limit) without touching write()/read() or
        # this constant's value for ordinary Pi sessions (contract section
        # 3.1: codex-host's stdio lines carry base64-free JSON http_request/
        # http_response records that can be larger than Pi's own protocol
        # ever needs to be; Pi's unrelated MAX_RECORD stays untouched).
        self.max_record=MAX_RECORD

    def image_labels(self):
        meta=decode(self.broker.docker_command(['image','inspect',self.image],maximum=128000))[0]
        labels=meta.get('Config',{}).get('Labels') or {}
        if labels.get('teruisi.pi.native-capabilities')!='1':
            raise ValueError('workspace_native_image_upgrade_required')
        return labels

    def start(self,labels=None,history=None):
        if labels is None:labels=self.image_labels()
        self.native_capabilities=True
        self.local_restore_protocol=labels.get('teruisi.pi.local-restore')=='1'
        self.local_bound=False
        proc = self.broker.popen(['start','--attach','--interactive',self.container])
        with self.lock:self.proc = proc
        threading.Thread(target=self.read,args=(proc,),daemon=True).start()
        # stderr is drained, bounded and discarded; never persisted as evidence.
        threading.Thread(target=self.drain_stderr,args=(proc,),daemon=True).start()
        from .workspace import value_get, register_session
        bootstrap={'type':'runner_init','skillVersion':self.skill_version,'skillIds':[s['id'] for s in self.skills]}
        self.workspace_version=labels.get('teruisi.pi.workspace')
        expected_session=value_get(self,'currentSessionId')
        if self.workspace_version=='2':bootstrap['sessionId']=expected_session or 'conversation'
        self.write(bootstrap)
        state = self.rpc('get_state',{},timeout=35)
        if not state.get('success'):
            raise ValueError('pi_startup_failed')
        if expected_session is not None:
            expected_file=value_get(self,'sessions',{}).get(expected_session)
            proof=history if history is not None else value_get(self,'stoppedHistory')
            new=state['data']
            empty=proof=={'sessionId':expected_session,'seq':self.last_seq,'empty':True} and new.get('messageCount')==0
            if not empty and (new.get('sessionId')!=expected_session or expected_file and new.get('sessionFile')!=expected_file):
                raise ValueError('workspace_history_identity_changed')
            if empty and new.get('sessionId')!=expected_session:
                from .workspace import value_set
                registry=value_get(self,'sessions',{})
                registry.pop(expected_session,None)
                value_set(self,'sessions',registry)
        for command in [('set_auto_retry',{'enabled':False}),('set_auto_compaction',{'enabled':False})]:
            if not self.rpc(*command).get('success'):
                raise ValueError('pi_settings_rejected')
        commands = self.rpc('get_commands',{}).get('data',{}).get('commands',[])
        catalog=self.rpc('prompt',{'message':'/runner-catalog'})
        if not catalog.get('success') or catalog.get('data',{}).get('disposition')!='handled':raise ValueError('skill_catalog_unavailable')
        found = {x.get('name') for x in commands if x.get('source')=='skill'}
        discovered=getattr(self,'skills_catalog',{}).get('selected',[])
        if found != {'skill:'+x['name'] for x in discovered}:raise ValueError('skill_discovery_failed')
        for command in commands:
            if command.get('source')=='skill' and not command.get('sourceInfo',{}).get('path','').startswith('/opt/pi/skill-bundles/'+self.skill_version+'/'):
                raise ValueError('skill_source_mismatch')
        self.commands = commands
        register_session(self)
        self.baseline_processes=set(self.broker.process_inventory(self))
        from .workspace import value_set
        value_set(self,'baselineProcesses',sorted(self.baseline_processes))

    def drain_stderr(self,proc=None):
        proc=proc or self.proc
        size = 0
        try:
            while True:
                raw = proc.stderr.read(4096)
                with self.lock:
                    if self.proc is not proc:return
                    if not raw:return
                    size += len(raw)
                    if size > 1024*1024:self.fail('pi_stderr_limit');return
        finally:proc.stderr.close()

    def write(self, record, expected_proc=None):
        raw=encode(record)+b'\n'
        if len(raw)>self.max_record:
            raise ValueError('rpc_record_limit')
        with self.lock:
            if expected_proc is not None and self.proc is not expected_proc:return
            target=expected_proc or self.proc
        with self.write_lock:
            if target is None:raise ValueError('rpc_process_unavailable')
            target.stdin.write(raw)
            target.stdin.flush()

    def rpc(self, command, payload, timeout=15, rpc_id=None):
        rpc_id = rpc_id or 'control-'+uuid.uuid4().hex
        result = queue.Queue(maxsize=1)
        with self.lock:
            self.pending[rpc_id]=result
        try:
            self.write({'id':rpc_id,'type':command,**payload})
            try:
                return result.get(timeout=timeout)
            except queue.Empty as error:
                self.fail('rpc_result_unknown')
                raise ValueError('rpc_result_unknown') from error
        finally:
            with self.lock:
                self.pending.pop(rpc_id,None)

    def begin_prompt(self,job,message):
        """Prompt preflight may await ordinary extension UI for a long time.

        Return the persisted dispatch state promptly, leaving one real RPC wait
        alive. GET/state and UI controls remain usable without resending prompt.
        """
        ready=threading.Event()
        def send():
            try:
                self.rpc('prompt',{'message':message},timeout=max(1,self.deadline-time.monotonic()),rpc_id=job['operationId']+':prompt')
            except Exception:self.fail('prompt_outcome_unknown')
            finally:ready.set()
        threading.Thread(target=send,daemon=True).start()
        ready.wait(.5)

    def fail(self, code):
        with self.lock:
            if self.phase == 'disposed':
                return
            self.phase,self.error,self.revoked='unknown',code,True
        self.broker.save_session(self)

    def read(self,proc=None):
        proc=proc or self.proc
        try:
            while True:
                # Binary readline splits only LF, preserving U+2028 and U+2029.
                raw=proc.stdout.readline(self.max_record+1)
                # A replaced process may release buffered records after its
                # attach pipe was closed. None belong to the new Pi instance.
                if self.proc is not proc:return
                if not raw:
                    with self.lock:
                        if self.phase not in {'disposed','frozen','freezing','stopped'} and self.proc is proc:
                            self.fail('pi_process_exited')
                    return
                if len(raw)>self.max_record or not raw.endswith(b'\n'):
                    raise ValueError('rpc_record_limit')
                record=decode(raw[:-1].removesuffix(b'\r'))
                with self.lock:
                    # Process replacement uses this same lock. Decode is outside
                    # it; checking and applying the decoded record are atomic.
                    if self.proc is not proc:return
                    self._apply_record(record,proc)
        except Exception:
            with self.lock:
                if self.proc is proc:self.fail('rpc_protocol_unknown')
        finally:proc.stdout.close()

    def _apply_record(self,record,proc):
        if not isinstance(record,dict) or not isinstance(record.get('type'),str):raise ValueError('invalid_rpc_record')
        kind=record['type']
        if kind=='extension_ui_request':
            if record.get('method')=='input' and record.get('title')=='pi-gateway-v1':
                threading.Thread(target=self.gateway_call,args=(record,proc),daemon=True).start()
            else:
                from .workspace import handle_ui
                handle_ui(self,record)
            return
        if kind=='response':
            waiter=self.pending.get(record.get('id'))
            if self.active and record.get('id')==self.active['operationId']+':prompt':
                self.prompt_response_seq=self.broker.ledger.event(self,record)['eventSeq']
                disposition=record.get('data',{}).get('disposition')
                if self.phase not in {'unknown','disposed','frozen','freezing'}:
                    if not record.get('success'):self.phase,self.error='failed','prompt_rejected'
                    elif disposition=='handled':
                        self.phase='handled';self.revoked=True;self.files_collected=True
                        self.terminal_receipt={'operationId':self.active['operationId'],'status':'handled','eventSeq':self.prompt_response_seq,'files':[]}
                    elif disposition=='started':
                        if self.phase=='dispatching':self.phase='accepted'
                    else:self.fail('unexpected_prompt_disposition')
                    self.broker.save_session(self)
            if waiter:waiter.put_nowait(record)
            return
        if kind=='bash_execution_update':
            from .workspace import observe_bash
            observe_bash(self,record)
            return
        if self.active:
            from .workspace import observe_event
            observe_event(self,record)
            item=self.broker.ledger.event(self,record)
            if self.phase in {'disposed','frozen','freezing','unknown'}:return
            if kind=='agent_start':self.phase='running'
            elif kind=='message_end' and record.get('message',{}).get('role')=='assistant':
                stop=record['message'].get('stopReason')
                if stop in {'error','aborted'}:self.error=stop
            elif kind=='agent_settled':
                self.phase='settling';self.settled_event_seq=item['eventSeq']
                threading.Thread(target=self.complete,daemon=True).start()

    def bind(self, gateway, model=None, admission=None):
        with self.metadata_lock:return self._bind(gateway,model,admission)

    def _bind(self, gateway, model=None, admission=None):
        if not isinstance(gateway,dict) or set(gateway)!={'url','capability'} or gateway['url']!=self.broker.gateway_url:
            raise ValueError('invalid_gateway_binding')
        if not isinstance(gateway['capability'],str) or not 16<=len(gateway['capability'])<=4096:
            raise ValueError('invalid_capability')
        return self._bind_settings(gateway,model,admission)

    def restore_local(self, admission, fallback_model=None):
        from .admission import check
        with self.metadata_lock:
            if admission is None:raise ValueError('admission_required')
            fence=check(self,admission)
            if fence['mode']=='switching':raise ValueError('mode_switching')
            if not getattr(self,'local_restore_protocol',False):raise ValueError('workspace_native_image_upgrade_required')
            metadata=self.local_restore_model(fallback_model)
            return self._bind_settings(None,metadata)

    def local_restore_model(self,fallback_model=None):
        from .workspace import value_get
        metadata=value_get(self,'localModel')
        if isinstance(metadata,dict):return metadata
        model=fallback_model
        fields={'contextWindow','maxTokens','reasoning','supportedThinkingLevels','thinkingLevel'}
        if (not isinstance(model,dict) or set(model)!=fields or
                any(type(model[k]) is not int or not 1<=model[k]<=9007199254740991 for k in ('contextWindow','maxTokens')) or
                type(model['reasoning']) is not bool or not isinstance(model['supportedThinkingLevels'],list) or
                any(level not in ('off','minimal','low','medium','high','xhigh','max') for level in model['supportedThinkingLevels']) or
                model['thinkingLevel'] not in model['supportedThinkingLevels']):
            raise ValueError('workspace_local_model_unavailable')
        return model

    def _bind_settings(self, gateway, model=None, admission=None):
        from .admission import install, check
        if admission is not None:install(self,admission)
        fence=check(self)
        if model is None:model=getattr(self,'model',None)
        if not isinstance(model,dict) or any(type(model.get(k)) is not int or model[k]<1 for k in ['contextWindow','maxTokens']) or type(model.get('reasoning')) is not bool:
            raise ValueError('model_metadata_required')
        projected={k:model[k] for k in ['contextWindow','maxTokens','reasoning']}
        supported=model.get('supportedThinkingLevels')
        if supported is not None and (not isinstance(supported,list) or not supported or any(x not in {'off','minimal','low','medium','high','xhigh','max'} for x in supported)):
            raise ValueError('invalid_thinking_levels')
        requested=model.get('thinkingLevel') or None
        if requested is not None and (supported is None or requested not in supported):raise ValueError('unsupported_thinking_level')
        if supported is not None:
            previous=getattr(self,'pi_state',{}).get('thinkingLevel')
            if requested is None and getattr(self,'effective_model',None) and previous and previous not in supported:raise ValueError('thinking_level_requires_explicit_change')
            if requested is None:requested=previous if previous in supported else supported[-1]
            projected['thinkingLevelMap']={level:level if level in supported else None for level in ['off','minimal','low','medium','high','xhigh','max']}
        self.model=projected;self.gateway=gateway;self.provider_thinking_levels=supported
        self.local_bound=False
        settings={'model':projected,'admission':fence,'thinkingLevel':requested}
        if gateway:settings['capability']=gateway['capability']
        arg=base64.b64encode(encode(settings)).decode()
        response=self.rpc('prompt',{'message':('/runner-bind ' if gateway else '/runner-restore ')+arg})
        if not response.get('success') or response.get('data',{}).get('disposition')!='handled':
            raise ValueError('capability_bind_failed')
        effective=self.rpc('get_state',{}).get('data',{}).get('model',{})
        if any(effective.get(k)!=v for k,v in self.model.items()):raise ValueError('model_metadata_not_effective')
        self.effective_model={k:effective[k] for k in ['contextWindow','maxTokens','reasoning']}
        if self.provider_thinking_levels is not None:self.effective_model['supportedThinkingLevels']=self.provider_thinking_levels
        from .workspace import register_session, value_set
        actual=register_session(self)
        if requested is not None and actual.get('thinkingLevel')!=requested:raise ValueError('thinking_readback_unknown')
        metadata={**projected,**({'supportedThinkingLevels':supported,'thinkingLevel':actual['thinkingLevel']} if supported is not None else {})}
        value_set(self,'localModel',metadata)
        self.local_bound=True

    def gateway_call(self, record, proc=None):
        with self.lock:
            if proc is not None and self.proc is not proc:return
            job = self.active
        request_id = record.get('id')
        try:
            if not job or not self.gateway or self.revoked or self.phase not in {'dispatching','accepted','running'}:
                raise ValueError('operation_revoked')
            payload=decode(record.get('placeholder',''))
            if not isinstance(payload,dict) or payload.get('capability')!=self.gateway['capability']:
                raise ValueError('capability_mismatch')
            if payload.get('kind') not in {'model','tool','file','admission'} or not re.fullmatch(r'[a-f0-9-]{36}',payload.get('requestId','')):
                raise ValueError('invalid_gateway_request')
            allowed={'model':{'kind','model','messages','tools','options','requestId','capability'},
                     'tool':{'kind','name','args','requestId','capability'},
                     'file':{'kind','fileId','requestId','capability'},
                     'admission':{'kind','name','args','requestId','capability'}}[payload['kind']]
            if set(payload)-(allowed|{'admission','toolCallId'}):
                raise ValueError('invalid_gateway_request')
            from .admission import check
            completion=payload['kind']=='admission' and payload.get('name')=='local_complete'
            if not completion:check(self,payload.get('admission'))
            wire={**{k:job[k] for k in IDENTITY},**payload}
            raw=encode(wire)
            digest=hashlib.sha256(raw).hexdigest()
            with self.broker.ledger.lock,self.broker.ledger.db:
                self.broker.ledger.db.execute('INSERT INTO gateway VALUES (?,?,?,?)',(job['operationId'],payload['requestId'],digest,'dispatching'))
            pending={'request':wire,'queue':queue.Queue(maxsize=1)}
            with self.lock:
                self.gateway_pending[payload['requestId']]=pending
            # The outside operation owns the configured timeout. Long model
            # requests are never cut down to a hardcoded local two-minute cap.
            while True:
                if self.active is not job or self.revoked or proc is not None and self.proc is not proc:raise ValueError('operation_revoked')
                remaining=self.deadline-time.monotonic()
                if remaining<=0:raise ValueError('gateway_result_unknown')
                try:response=pending['queue'].get(timeout=min(.5,remaining));break
                except queue.Empty:continue
            if self.active is not job or self.revoked or proc is not None and self.proc is not proc:
                raise ValueError('operation_revoked')
            if payload['kind']=='admission' and not response.get('error'):
                args=payload.get('args',{})
                if payload.get('name')=='local_admit':self.local_calls[args['toolCallId']]={'toolName':args['toolName'],'admission':payload['admission']}
                elif completion:self.local_calls.pop(args.get('toolCallId'),None)
            if payload['kind']=='file':
                file=response.get('file',response)
                if file.get('id',payload['fileId'])!=payload['fileId']:
                    raise ValueError('file_binding_mismatch')
                file={**file,'id':payload['fileId']}
                imported=self.broker.transfer(self,{'action':'import','files':[file]})
                response=imported['files'][0]
            with self.broker.ledger.lock,self.broker.ledger.db:
                self.broker.ledger.db.execute('UPDATE gateway SET status=? WHERE operation=? AND request=?',('complete',job['operationId'],payload['requestId']))
            with self.lock:
                self.gateway_pending.pop(payload['requestId'],None)
            self.write({'type':'extension_ui_response','id':request_id,'value':encode(response).decode()},expected_proc=proc)
        except Exception:
            # Requests may have reached the outside provider. Never retry under
            # another request ID, and never treat a transport failure as zero work.
            with self.lock:
                if self.active is job and not self.revoked and (proc is None or self.proc is proc):
                    self.error='gateway_unknown'
                    self.revoked=True
                    self.broker.ledger.event(self,{'type':'gateway_unknown'},job)
                if isinstance(locals().get('payload'),dict):self.gateway_pending.pop(payload.get('requestId'),None)
            try:self.write({'type':'extension_ui_response','id':request_id,'value':'{"error":"gateway_unknown"}'},expected_proc=proc)
            except (OSError,ValueError):pass

    def complete(self):
        if self.phase in {'disposed','frozen','unknown'}:return
        try:
            if getattr(self, 'artifacts', None):
                self.files = self.artifacts.collect(self)
            else:
                export = {'action': 'export'}
                if getattr(self, 'artifact_protocol', None) == 2:
                    export['before'] = self.before_files
                result = self.broker.transfer(self, export)
                self.files = [f for f in result['files'] if self.before_files.get(f['fileName']) != f['sha256']]
            self.phase = 'unknown' if self.error=='gateway_unknown' else ('aborted' if self.revoked or self.error=='aborted' else 'failed' if self.error else 'settled')
            if self.phase!='unknown':
                self.files_collected=True
                event=self.broker.ledger.event(self,{'type':'files_collected','count':len(self.files)})
                self.terminal_receipt={'operationId':self.active['operationId'],'status':self.phase,'eventSeq':event['eventSeq'],
                    'files':[f['sha256'] for f in self.files]}
        except Exception:
            self.phase,self.error='unknown','file_collection_unknown'
        self.revoked=True
        self.last_activity=time.monotonic()
        self.broker.save_session(self)
        if self.phase in {'settled','aborted','failed'}:
            from .workspace import apply_pending
            try:apply_pending(self)
            except Exception:self.fail('pending_control_unknown')

    def snapshot(self, after=0, operation_id=None):
        if type(after) is not int or after<0:
            raise ValueError('invalid_event_cursor')
        with self.broker.ledger.lock:
            rows=self.broker.ledger.db.execute('SELECT record FROM events WHERE workspace=? AND event_seq>? ORDER BY event_seq LIMIT 201',(self.key,after)).fetchall()
        events=[decode(row[0]) for row in rows[:200]]
        return {'status':self.phase,'state':{'phase':self.phase,'error':self.error,'busy':self.phase in {'dispatching','accepted','running','settling'},'image':self.image,'activeOperationId':self.active['operationId'] if self.active else None,
            'workspaceId':self.key,'skillVersion':getattr(self,'skill_version','1.0.0'),'skills':self.skills,'commands':getattr(self,'commands',[]),'model':getattr(self,'model',None),'effectiveModel':getattr(self,'effective_model',None),'restartStopVerified':getattr(self,'restart_stop_verified',False)},
            'events':events,'hasMore':len(rows)>200,'files':self.files if self.phase in {'settled','failed','aborted'} else [],
            'filesCollected':self.files_collected,'terminalReceipt':self.terminal_receipt,
            'pendingGatewayRequests':[p['request'] for p in self.gateway_pending.values()] if not self.revoked else []}


APPROVED_CONTAINER_RESOURCES = frozenset({
    (1073741824, 1073741824, 1000000000, 128),  # Legacy 1 vCPU / 1 GiB / 128 PIDs (pre-existing stopped shells)
    (2147483648, 2147483648, 2000000000, 512),  # Current 2 vCPU / 2 GiB / 512 PIDs
})


class Broker:
    def __init__(self, config):
        if os.name!='posix' or os.getuid()==0:
            raise ValueError('unprivileged_linux_required')
        if set(config)-{'docker','socket','image','keyFile','stateDirectory','gatewayUrl','namespace','limits'} or not {'docker','socket','image','keyFile','stateDirectory','gatewayUrl','namespace'}.issubset(config):
            raise ValueError('invalid_config')
        self.docker=str(Path(config['docker']).resolve(strict=True))
        if not Path(self.docker).is_file() or not re.fullmatch(r'sha256:[a-f0-9]{64}',config['image']):
            raise ValueError('pinned_image_required')
        socket=Path(config['socket'])
        if not socket.is_absolute() or not stat.S_ISSOCK(socket.lstat().st_mode) or socket.lstat().st_uid!=os.getuid():
            raise ValueError('rootless_owned_socket_required')
        self.state=private(config['stateDirectory'],True)
        self.key=private(config['keyFile']).read_bytes()
        if not 32<=len(self.key)<=128:
            raise ValueError('invalid_key')
        self.image=config['image']
        self.namespace=config['namespace']
        if not re.fullmatch(r'pi-[a-z0-9-]{3,40}',self.namespace):
            raise ValueError('invalid_namespace')
        self.gateway_url=config['gatewayUrl']
        if not re.fullmatch(r'http://127\.0\.0\.1:[0-9]{2,5}/api/ai/pi/gateway',self.gateway_url):
            raise ValueError('loopback_gateway_required')
        import fcntl
        self.lock_file=open(self.state/'broker.lock','a+b')
        fcntl.flock(self.lock_file,fcntl.LOCK_EX|fcntl.LOCK_NB)
        empty=self.state/'empty-docker-config'
        empty.mkdir(mode=0o700,exist_ok=True)
        self.env={'PATH':'/usr/bin:/bin','DOCKER_HOST':'unix://'+str(socket),'DOCKER_CONFIG':str(empty)}
        self.sessions,self.lock={},threading.RLock()
        self.limits=config.get('limits',{'workspaceBytes':1073741824,'workspaceFiles':5000,'idleSeconds':3600,'maxSessions':16})
        if (not isinstance(self.limits,dict) or set(self.limits)!={'workspaceBytes','workspaceFiles','idleSeconds','maxSessions'}
                or any(type(v) is not int for v in self.limits.values()) or not 8388608<=self.limits['workspaceBytes']<=2147483648
                or not 100<=self.limits['workspaceFiles']<=20000 or not 1<=self.limits['idleSeconds']<=86400 or not 1<=self.limits['maxSessions']<=16):
            raise ValueError('invalid_resource_limits')
        self.ledger=Ledger(self.state/'ledger.sqlite3')
        from .workspace import init_ledger
        init_ledger(self.ledger)
        from .skills import build
        self.skill_bundles={}
        for root in (Path(__file__).parent/'bundled_skills').iterdir():
            if root.is_dir():
                actual=build(root)
                if actual!=decode((root/'manifest.json').read_bytes()):raise ValueError('runner_skill_bundle_changed')
                self.skill_bundles[actual['version']]=actual
        self.preflight()
        from .workspace import recover_helpers
        recover_helpers(self)
        from .upgrade_linux import recover_intents
        recover_intents(self)
        self.rebuild_unknown_references()
        self.stop_monitor=threading.Event()
        threading.Thread(target=self.monitor,daemon=True).start()

    def monitor(self):
        while not self.stop_monitor.wait(1):
            for session in list(self.sessions.values()):
                try:
                    from .workspace import expire_activities
                    if expire_activities(session):continue
                except Exception:
                    session.fail('activity_stop_unknown');continue
                if getattr(session,'workspace_maintenance',False):continue
                if session.phase in {'disposed','unknown','frozen','stopped','updating','creating'} or session.proc is None:continue
                try:
                    from .workspace import value_get, apply_pending, record_stop_history
                    from .codex import CodexSession
                    if any(value_get(session,key) for key in ('pendingModel','pendingThinking','pendingSkillsReload')):apply_pending(session)
                    quota=self.transfer(session,{'action':'quota','bytes':self.limits['workspaceBytes'],'files':self.limits['workspaceFiles']})
                    if quota['exceeded']:
                        session.revoked=True
                        self.ledger.event(session,{'type':'workspace_quota_exceeded','softLimit':True})
                        session.phase='freezing';session.error='workspace_quota_exceeded'
                        self.docker_command(['stop','--time','2',session.container],timeout=10)
                        state=decode(self.docker_command(['inspect','--format','{{json .State}}',session.container],maximum=10000))
                        if state.get('Running'):raise ValueError('quota_stop_unknown')
                        session.phase='frozen'
                        self.save_session(session)
                    elif session.phase in {'idle','settled','handled','aborted','failed'} and not self.workspace_active(session) and time.monotonic()-session.last_activity>(
                            min(self.limits['idleSeconds'],600) if value_get(session,'prewarmUnprompted') else self.limits['idleSeconds']):
                        current=set(self.process_inventory(session))
                        background=current-getattr(session,'baseline_processes',set())
                        session.background_process_count=len(background)
                        if background:continue
                        # Contract 7.2: CodexSession implements its own idle-stop
                        # evidence, never Pi's register_session()-based one.
                        session.record_stop_history() if isinstance(session,CodexSession) else record_stop_history(session)
                        with session.lock:old,session.proc=session.proc,None
                        if old is None:continue
                        old.stdin.close()
                        try:old.wait(timeout=15)
                        except subprocess.TimeoutExpired as error:raise ValueError('idle_stop_unknown') from error
                        session.phase='stopped';self.save_session(session)
                except Exception:
                    if session.phase not in {'disposed','updating','stopped'}:session.fail('workspace_guard_unknown')

    def popen(self,args):
        return subprocess.Popen([self.docker,*args],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=self.env,shell=False,bufsize=0)

    def workspace_active(self,session):
        with self.ledger.lock:
            active=self.ledger.db.execute("SELECT 1 FROM workspace_controls WHERE workspace=? AND status IN ('dispatching','accepted','queued') LIMIT 1",(session.key,)).fetchone()
            activity=self.ledger.db.execute("SELECT 1 FROM workspace_activities WHERE workspace=? AND status='active' LIMIT 1",(session.key,)).fetchone()
        return bool(active or activity or session.ui_pending or getattr(session,'workspace_maintenance',False)
                    or getattr(session,'bash_control',None) or any(t.status in {'starting','running'} for t in session.terminals.values()))

    def process_inventory(self,session):
        # Return only immutable PID/start-tick identities, never shell arguments,
        # environment, or arbitrary process output. Exclude the observer itself.
        code="""import os,pathlib,json
result=[]
for p in pathlib.Path('/proc').iterdir():
 if not p.name.isdigit() or int(p.name)==os.getpid():continue
 try:
  fields=(p/'stat').read_text().rsplit(')',1)[1].split()
  if fields[0]!='Z':result.append(p.name+':'+fields[19])
 except (FileNotFoundError,PermissionError,ProcessLookupError):pass
print(json.dumps(result))
"""
        return decode(self.docker_command(['exec',session.container,'python3','-I','-B','-c',code],maximum=16384))

    def managed_containers(self):
        raw=self.docker_command(['ps','-aq','--filter','label=teruisi.pi.namespace='+self.namespace],maximum=10000)
        return raw.decode().split()

    def rebuild_unknown_references(self):
        from .workspace import value_get
        with self.ledger.lock:
            rows=self.ledger.db.execute('SELECT workspace,identity,container,volume,status,seq,container_id,image FROM sessions').fetchall()
        known={row[2]:row for row in rows}
        loaded=set()
        for container_id in self.managed_containers():
            meta=decode(self.docker_command(['inspect',container_id],maximum=128000))[0]
            name=meta.get('Name','').removeprefix('/')
            row=known.get(name)
            if not row:
                from .upgrade_linux import retained_reference
                if retained_reference(self,name,meta.get('Id')):
                    if meta.get('State',{}).get('Running'):raise ValueError('retained_upgrade_container_running')
                    continue
                raise ValueError('unregistered_namespace_container')
            key,raw,container,volume,status,seq,saved_id,saved_image=row;identity=decode(raw)
            from .upgrade_linux import retained_reference
            if key!=workspace_key(identity) or (container!=self.namespace+'-'+key[:32] and not retained_reference(self,container,saved_id)):raise ValueError('persisted_workspace_binding_changed')
            if volume!=container+'-workspace':
                with self.ledger.lock:
                    upgrades=self.ledger.db.execute('SELECT intent FROM workspace_upgrades WHERE workspace=?',(key,)).fetchall()
                if not any(volume in {decode(item[0]).get('newVolume'),decode(item[0]).get('oldVolume')} for item in upgrades):raise ValueError('persisted_workspace_binding_changed')
            from .codex import CodexSession, engine_for_key
            if engine_for_key(self,key)=='codex':
                session=CodexSession(self,identity,container,volume,[])
                session.skill_version='1.0.0'
            else:
                version=identity.get('skillVersion') or '1.0.0'
                bundle=self.skill_bundles.get(version)
                if not bundle:raise ValueError('persisted_skill_version_unavailable')
                selected=identity.get('skillIds',[s['id'] for s in bundle['skills']])
                session=Session(self,identity,container,volume,[s for s in bundle['skills'] if s['id'] in selected])
                session.skill_version=version
            session.container_id=saved_id
            session.image=saved_image or self.image
            session.last_seq=seq
            loaded.add(key)
            if value_get(session,'retainedShell') and (status=='stopped' or saved_id is None):
                # A name appeared after verified deletion. Never adopt it.
                session.fail('retained_workspace_container_conflict')
                self.sessions[key]=session
                continue
            verified=self.inspect(session)
            if verified.get('Id')!=meta.get('Id'):raise ValueError('startup_container_identity_changed')
            if status in {'unknown','frozen'}:
                session.phase=status;session.error='broker_restart_unknown' if status=='unknown' else 'workspace_quota_exceeded'
                session.active={k:identity[k] for k in IDENTITY};session.revoked=True
                if status=='unknown':
                    # A lost pipe does not stop orphaned bash descendants. Freeze
                    # the exact verified container, retaining both unknown outcome
                    # and volume; never adopt/replay its Pi or provider work.
                    if verified.get('State',{}).get('Running'):
                        if verified.get('State',{}).get('Paused'):self.docker_command(['unpause',verified['Id']])
                        self.docker_command(['stop','--time','2',verified['Id']],timeout=10)
                    stopped=decode(self.docker_command(['inspect',verified['Id']],maximum=128000))[0]
                    if stopped.get('Id')!=verified['Id'] or stopped.get('State',{}).get('Running'):
                        raise ValueError('unknown_container_stop_unverified')
                    session.restart_stop_verified=True
                    self.ledger.event(session,{'type':'unknown_container_stopped','stopVerified':True})
                self.sessions[key]=session
                self.save_session(session)
            elif status in {'idle','settled','handled','aborted','failed','stopped'}:
                session.baseline_processes=set(value_get(session,'baselineProcesses',[]))
                if verified.get('State',{}).get('Running'):
                    if verified.get('State',{}).get('Paused'):self.docker_command(['unpause',verified['Id']])
                    current=set(self.process_inventory(session))
                    extra=current-session.baseline_processes if session.baseline_processes else current
                    self.docker_command(['stop','--time','2',verified['Id']],timeout=10)
                    stopped=decode(self.docker_command(['inspect',verified['Id']],maximum=128000))[0]
                    if stopped.get('State',{}).get('Running'):raise ValueError('idle_container_stop_unverified')
                    session.phase='unknown' if extra else 'stopped'
                    session.error='orphan_background_unknown' if extra else None
                    session.revoked=bool(extra)
                else:session.phase='stopped'
                self.sessions[key]=session;self.save_session(session)
        for key,raw,name,volume,status,seq,saved_id,saved_image in rows:
            if key in loaded or status not in {'stopped','unknown'}:continue
            identity=decode(raw)
            from .codex import CodexSession, engine_for_key
            is_codex=engine_for_key(self,key)=='codex'
            session=CodexSession(self,identity,name,volume,[]) if is_codex else Session(self,identity,name,volume,[])
            marker=value_get(session,'retainedShell')
            intent=value_get(session,'reclaimIntent') if status=='unknown' else None
            hold=value_get(session,'resumeHold') if status=='unknown' else None
            # Review fix (item 8): a broker crash before docker create ever
            # completed for a prewarm create leaves exactly this shape --
            # status 'unknown' (Ledger.__init__'s own restart normalization),
            # no real container (never matched in the first loop above, so
            # `key` is not in `loaded`), last_seq==0 (prompt() is the only
            # thing that ever advances it, and this session never got that
            # far), and the prewarmUnprompted marker set (persisted *before*
            # the container create attempt -- see create()'s own comment on
            # that ordering) with none of retainedShell/reclaimIntent/
            # resumeHold. Left alone this row is a permanent ghost: never
            # adopted into self.sessions (falls through the `continue` just
            # below with no marker), yet still matched by create()'s own
            # unconditional `if old_key==key: raise
            # ValueError('persisted_workspace_unavailable')` ledger scan for
            # a brand-new real create on the same workspace_key forever.
            # Discarded here instead -- the same narrow, documented
            # exception to "unknown is never taken over" that create()'s own
            # _discard_unknown_prewarm_and_rebuild already carves out for
            # this exact prewarm shape, just applied at startup instead of
            # at create() time since there is no live Session object here to
            # route through that method.
            if (not marker and not intent and not hold and status=='unknown'
                    and seq==0 and value_get(session,'prewarmUnprompted') and saved_id is None):
                with self.ledger.lock,self.ledger.db:
                    self.ledger.db.execute("UPDATE commands SET status='discarded' WHERE workspace=? AND status IN ('dispatching','unknown')",(key,))
                    self.ledger.db.execute('DELETE FROM sessions WHERE workspace=?',(key,))
                    self.ledger.db.execute("DELETE FROM workspace_values WHERE workspace=? AND name='prewarmUnprompted'",(key,))
                continue
            if not marker and not intent and not hold:continue
            session.container_id=saved_id;session.image=saved_image
            session.last_seq=seq;session.revoked=True;session.phase=status
            try:
                if is_codex:
                    session.skill_version='1.0.0'
                else:
                    version=identity['skillVersion']
                    selected=identity['skillIds']
                    bundle=self.skill_bundles[version]
                    session.skills=[s for s in bundle['skills'] if s['id'] in selected]
                    if len(session.skills)!=len(selected):raise ValueError('persisted_skill_selection_changed')
                    session.skill_version=version
                if marker:self.verify_retained(session)
            except Exception:session.fail('retained_workspace_unverified')
            self.sessions[key]=session

    def docker_command(self,args,raw=None,timeout=15,maximum=MAX_RESPONSE):
        proc=self.popen(args)
        chunks,errors=[],[]
        def reader():
            size=0
            while True:
                chunk=proc.stdout.read(65536)
                if not chunk: return
                size+=len(chunk)
                if size>maximum:
                    errors.append('docker_output_limit');proc.kill();return
                chunks.append(chunk)
        def stderr():
            size=0
            while True:
                chunk=proc.stderr.read(4096)
                if not chunk:return
                size+=len(chunk)
                if size>65536:errors.append('docker_stderr_limit');proc.kill();return
        def writer():
            try:
                if raw:proc.stdin.write(raw);proc.stdin.flush()
            except (OSError,ValueError):pass
            finally:proc.stdin.close()
        threads=[threading.Thread(target=f,daemon=True) for f in [reader,stderr,writer]]
        for thread in threads:thread.start()
        try:proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            proc.kill();proc.wait(timeout=2);raise ValueError('docker_result_unknown') from error
        finally:
            for thread in threads:thread.join(timeout=2)
            proc.stdout.close();proc.stderr.close()
        if any(t.is_alive() for t in threads) or errors:raise ValueError('docker_output_limit')
        if proc.returncode:raise ValueError('docker_command_failed')
        return b''.join(chunks)

    def preflight(self):
        info=decode(self.docker_command(['info','--format','{{json .}}'],maximum=128000))
        security=' '.join(info.get('SecurityOptions',[]))
        if (info.get('OSType')!='linux' or 'rootless' not in security or 'seccomp' not in security or info.get('CgroupVersion')!='2' or info.get('CgroupDriver')!='systemd'
                or any(info.get(k) is not True for k in ['MemoryLimit','SwapLimit','PidsLimit','CpuCfsQuota'])):
            raise ValueError('rootless_isolation_unavailable')
        image=decode(self.docker_command(['image','inspect',self.image],maximum=128000))[0]
        if image.get('Id')!=self.image or image.get('Os')!='linux' or image['Config'].get('Volumes') or image['Config'].get('Entrypoint')!=['node','/opt/pi/entrypoint.mjs']:
            raise ValueError('unapproved_image')

    def transfer(self,session,payload):
        raw=self.docker_command(['exec','--interactive',session.container,'python3','-I','-B','/opt/pi/file-transfer.py'],raw=encode(payload),maximum=MAX_RESPONSE)
        result=decode(raw)
        if not isinstance(result,dict) or result.get('error'):
            raise ValueError('file_transfer_rejected')
        return result

    def workspace_mutate(self,session,payload):
        """Freeze *all* model/PTY writers before expected-SHA compare and commit.

        flock cannot coordinate arbitrary user shell programs. The fixed helper
        therefore runs in a separate constrained container while the exact owner
        container and every one of its processes are paused by the engine.
        """
        with session.lock:
            session.workspace_maintenance=True
            original=self.inspect(session)
            if original['State'].get('Paused') or not original['State'].get('Running'):
                session.workspace_maintenance=False
                raise ValueError('workspace_not_running')
            attached=self.docker_command(['ps','-q','--no-trunc','--filter','volume='+session.volume]).decode().split()
            if attached!=[session.container_id]:
                session.workspace_maintenance=False
                raise ValueError('workspace_shared_writer')
            helper=session.container+'-files-'+uuid.uuid4().hex[:12]
            with self.ledger.lock,self.ledger.db:
                self.ledger.db.execute('INSERT INTO workspace_helpers VALUES (?,?,?,?,?,?)',(session.key,helper,None,session.image,session.volume,'creating'))
            paused=False
            try:
                self.docker_command(['pause',session.container_id])
                paused=True
                actual=self.inspect(session)
                if actual['Id']!=original['Id'] or actual['State'].get('Paused') is not True:raise ValueError('workspace_pause_unknown')
                args=['create','--pull=never','--name',helper,'--network=none','--read-only','--user=65532:65532',
                      '--cap-drop=ALL','--security-opt=no-new-privileges:true','--cpus=1','--memory=128m','--memory-swap=128m','--pids-limit=16',
                      '--ulimit=nofile=64:64','--ulimit=core=0:0','--ulimit=fsize=16777216:16777216','--log-driver=none',
                      '--ipc=private','--cgroupns=private','--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=16m,mode=1777',
                      '--label','teruisi.pi.file-helper='+session.key,'--mount','type=volume,src='+session.volume+',dst=/workspace',
                      '--entrypoint','python3','--interactive',session.image,'-I','-B','/opt/pi/workspace-files.py']
                helper_id=self.docker_command(args).decode().strip()
                if not re.fullmatch(r'[a-f0-9]{64}',helper_id):raise ValueError('workspace_helper_identity_unknown')
                with self.ledger.lock,self.ledger.db:
                    self.ledger.db.execute("UPDATE workspace_helpers SET id=?,status='dispatching' WHERE workspace=? AND name=?",(helper_id,session.key,helper))
                result=decode(self.docker_command(['start','--attach','--interactive',helper_id],raw=encode(payload),timeout=25))
                after=self.inspect(session)
                if after['Id']!=original['Id'] or after['State'].get('Paused') is not True:raise ValueError('workspace_pause_unknown')
                return result
            finally:
                # A timed-out helper can still be writing. Stop and prove its
                # absence before allowing the owner container to resume.
                remaining=self.docker_command(['ps','-aq','--filter','name=^/'+helper+'$']).strip()
                if remaining:
                    self.docker_command(['rm','--force',helper])
                    if self.docker_command(['ps','-aq','--filter','name=^/'+helper+'$']).strip():
                        session.fail('workspace_helper_unknown')
                        raise ValueError('workspace_helper_unknown')
                if paused:
                    self.docker_command(['unpause',session.container_id])
                    resumed=self.inspect(session)
                    if resumed['State'].get('Paused') or not resumed['State'].get('Running'):
                        session.fail('workspace_resume_unknown')
                        raise ValueError('workspace_resume_unknown')
                session.workspace_maintenance=False
                with self.ledger.lock,self.ledger.db:
                    self.ledger.db.execute("UPDATE workspace_helpers SET status='complete' WHERE workspace=? AND name=?",(session.key,helper))

    def save_session(self,session):
        with self.ledger.lock,self.ledger.db:
            self._save_session(session)

    def _save_session(self,session):
        stored={**(session.active or session.identity),'skillVersion':getattr(session,'skill_version',None),'skillIds':[s['id'] for s in session.skills]}
        stored={k:v for k,v in stored.items() if k in {*IDENTITY,'skillVersion','skillIds'}}
        persisted_phase='frozen' if getattr(session,'frozen_workspace',False) and session.phase=='disposed' else session.phase
        self.ledger.db.execute('INSERT OR REPLACE INTO sessions VALUES (?,?,?,?,?,?,?,?)',(session.key,encode(stored),session.container,session.volume,persisted_phase,session.last_seq,session.container_id,session.image))

    def inspect(self,session):
        container=decode(self.docker_command(['inspect',session.container],maximum=128000))[0]
        host=container['HostConfig'];mounts=container.get('Mounts',[])
        volumes=[m for m in mounts if m.get('Type')=='volume']
        if ((session.container_id and session.container_id!=container.get('Id')) or container.get('Name')!='/'+session.container
                or container.get('Image')!=session.image or container['Config'].get('User')!='65532:65532' or host.get('NetworkMode')!='none' or not host.get('ReadonlyRootfs')
                or host.get('Privileged') or host.get('Binds') or host.get('Devices') or set(host.get('CapDrop') or [])!={'ALL'} or host.get('SecurityOpt')!=['no-new-privileges:true']
                or host.get('IpcMode')!='private' or host.get('CgroupnsMode')!='private' or host.get('LogConfig',{}).get('Type')!='none'
                or (host.get('Memory'),host.get('MemorySwap'),host.get('NanoCpus'),host.get('PidsLimit')) not in APPROVED_CONTAINER_RESOURCES
                or len(volumes)!=1 or volumes[0].get('Name')!=session.volume or volumes[0].get('Destination')!='/workspace'
                or any(m.get('Type') not in {'volume','tmpfs'} for m in mounts)
                or container['Config'].get('Labels',{}).get('teruisi.pi.workspace')!=session.key
                or container['Config'].get('Labels',{}).get('teruisi.pi.namespace')!=self.namespace):
            raise ValueError('container_contract_mismatch')
        self.inspect_volume(session)
        session.container_id=container['Id']
        return container

    def inspect_volume(self,session):
        volume=decode(self.docker_command(['volume','inspect',session.volume],maximum=64000))[0]
        if (volume.get('Name')!=session.volume or volume.get('Driver')!='local' or volume.get('Options')
                or volume.get('Labels',{}).get('teruisi.pi.workspace')!=session.key
                or volume.get('Labels',{}).get('teruisi.pi.namespace')!=self.namespace):raise ValueError('volume_owner_mismatch')
        return volume

    def shell_binding(self,session):
        return {'workspaceId':session.key,'containerId':session.container_id,'image':session.image,
                'volume':session.volume,'lastSeq':session.last_seq}

    def container_exists(self,name,by_id=False):
        return bool(self.docker_command(['ps','-aq','--filter',('id='+name) if by_id else ('name=^/'+name+'$')]).strip())

    def verify_retained(self,session):
        from .workspace import value_get
        marker=value_get(session,'retainedShell')
        if (not isinstance(marker,dict) or not re.fullmatch(r'[a-f0-9]{64}',marker.get('containerId',''))
                or marker!={**self.shell_binding(session),'containerId':marker['containerId'],'volumeSha256':marker.get('volumeSha256')}
                or session.container_id is not None or session.container!=self.namespace+'-'+session.key[:32]
                or not re.fullmatch(r'sha256:[a-f0-9]{64}',session.image or '')
                or self.container_exists(session.container) or self.container_exists(marker['containerId'],by_id=True)):
            raise ValueError('retained_workspace_identity_changed')
        if self.volume_sha256(session)!=marker['volumeSha256'] or self.volume_users(session):
            raise ValueError('retained_workspace_volume_changed')
        return marker

    def volume_sha256(self,session):
        volume=self.inspect_volume(session)
        if not volume.get('CreatedAt') or not volume.get('Mountpoint'):raise ValueError('volume_identity_unverified')
        return hashlib.sha256(encode({k:volume[k] for k in ('Name','CreatedAt','Mountpoint','Labels','Driver')})).hexdigest()

    def volume_users(self,session):
        return self.docker_command(['ps','-aq','--no-trunc','--filter','volume='+session.volume],maximum=10000).decode().split()

    def container_args(self,session):
        labels=['--label','teruisi.pi.namespace='+self.namespace,'--label','teruisi.pi.workspace='+session.key]
        return ['create','--pull=never','--name',session.container,*labels,'--network=none','--read-only','--user=65532:65532','--cap-drop=ALL','--security-opt=no-new-privileges:true',
                '--cpus=2','--memory=2g','--memory-swap=2g','--pids-limit=512','--ulimit=nofile=256:256','--ulimit=core=0:0','--ulimit=fsize=268435456:268435456',
                '--restart=no','--log-driver=none','--ipc=private','--cgroupns=private','--shm-size=16m','--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=512m,mode=1777',
                '--mount','type=volume,src='+session.volume+',dst=/workspace','--workdir=/workspace','--interactive',session.image]

    def reclaim_stopped(self,session,control_id,expected,require_local=False):
        from .workspace import Rejected, verify_stopped_history
        from .upgrade_linux import retained_reference
        from .codex import CodexSession
        with self.lock,session.lock:
            if (getattr(self,'closing',False) or session.phase!='stopped' or session.proc is not None or
                    not session.container_id or expected!=self.shell_binding(session)
                    or session.container!=self.namespace+'-'+session.key[:32]
                    or retained_reference(self,session.container,session.container_id)
                    or self.workspace_unresolved(session,control_id)):
                raise Rejected('reclaim_workspace_unverified')
            if any(getattr(session,k,None) for k in ('gateway_pending','local_calls','ui_pending','queued_controls','bash_control',
                    'executing_controls','workspace_maintenance','resource_installing')) or any(
                        t.status in {'starting','running','unknown'} for t in session.terminals.values()):
                raise Rejected('reclaim_workspace_active')
            try:
                labels=session.image_labels()
                if require_local:self.require_local_restore(session,labels)
            except ValueError as error:
                if str(error) not in {'workspace_native_image_upgrade_required','workspace_local_model_unavailable'}:raise
                raise Rejected(str(error)) from error
            actual=self.inspect(session)
            if actual.get('State',{}).get('Status')!='exited' or actual['State'].get('Running') is not False or actual['State'].get('Pid')!=0:
                raise Rejected('reclaim_container_not_stopped')
            if self.volume_users(session)!=[actual['Id']]:
                raise Rejected('reclaim_volume_in_use')
            session.verify_stopped_history() if isinstance(session,CodexSession) else verify_stopped_history(session)
            marker={**expected,'volumeSha256':self.volume_sha256(session)}
            # Intent survives a lost rm response and suppresses replays after a
            # broker crash. No force, name-targeted delete or volume delete.
            with self.ledger.lock,self.ledger.db:
                session.phase='reclaiming';self._save_session(session)
                self.ledger.db.execute('INSERT OR REPLACE INTO workspace_values VALUES (?,?,?)',(session.key,'reclaimIntent',encode(marker)))
            self.docker_command(['rm',actual['Id']])
            if self.container_exists(session.container) or self.container_exists(actual['Id'],by_id=True):
                raise ValueError('reclaim_shell_absence_unverified')
            if self.volume_sha256(session)!=marker['volumeSha256'] or self.volume_users(session):
                raise ValueError('reclaim_volume_changed')
            with self.ledger.lock,self.ledger.db:
                session.container_id=None;session.phase='stopped';session.gateway=None;session.revoked=True
                self._save_session(session)
                self.ledger.db.execute('INSERT OR REPLACE INTO workspace_values VALUES (?,?,?)',(session.key,'retainedShell',encode(marker)))
                self.ledger.db.execute('DELETE FROM workspace_values WHERE workspace=? AND name=?',(session.key,'reclaimIntent'))
                result={**expected,'containerRemoved':True,'volumePreserved':True}
                self.ledger.db.execute("UPDATE workspace_controls SET status='completed',result=? WHERE workspace=? AND id=?",
                    (encode({'result':result}),session.key,control_id))
            return result

    def workspace_unresolved(self,session,control_id):
        key=session.key
        with self.ledger.lock:
            return any(self.ledger.db.execute(sql,params).fetchone() for sql,params in (
                ("SELECT 1 FROM workspace_controls WHERE workspace=? AND id!=? AND status NOT IN ('completed','handled','failed') LIMIT 1",(key,control_id)),
                ("SELECT 1 FROM workspace_terminals WHERE workspace=? AND status IN ('starting','running','unknown') LIMIT 1",(key,)),
                ("SELECT 1 FROM terminal_inputs WHERE workspace=? AND status IN ('dispatching','unknown') LIMIT 1",(key,)),
                ("SELECT 1 FROM workspace_helpers WHERE workspace=? AND status!='complete' LIMIT 1",(key,)),
                ("SELECT 1 FROM workspace_activities WHERE workspace=? AND status IN ('active','unknown') LIMIT 1",(key,)),
                ("SELECT 1 FROM workspace_upgrades WHERE workspace=? AND status!='complete' LIMIT 1",(key,)),
                ("SELECT 1 FROM commands WHERE status IN ('dispatching','unknown') AND (workspace=? OR operation=? OR operation IN (SELECT operation FROM events WHERE workspace=?)) LIMIT 1",
                    (key,(session.active or session.identity)['operationId'],key)),
                ("SELECT 1 FROM gateway WHERE status IN ('dispatching','unknown') AND (operation=? OR operation IN (SELECT operation FROM events WHERE workspace=?)) LIMIT 1",
                    ((session.active or session.identity)['operationId'],key))))

    def require_local_restore(self,session,labels,fallback_model=None):
        if labels.get('teruisi.pi.local-restore')!='1':
            raise ValueError('workspace_native_image_upgrade_required')
        session.local_restore_model(fallback_model)

    def preserve_resume_failure(self,session,reason,*,stop=False):
        with session.lock,self.ledger.lock,self.ledger.db:
            session.phase,session.error,session.revoked,session.gateway='unknown',reason,True,None
            self._save_session(session)
            hold={'reason':reason,**self.shell_binding(session)}
            self.ledger.db.execute('INSERT OR REPLACE INTO workspace_values VALUES (?,?,?)',
                (session.key,'resumeHold',encode(hold)))
        if stop and session.container_id:
            try:
                actual=self.inspect(session)
                if actual['State'].get('Running') is True:
                    if actual['State'].get('Paused'):self.docker_command(['unpause',actual['Id']])
                    self.docker_command(['stop','--time','2',actual['Id']],timeout=10)
                session.restart_stop_verified=self.inspect(session)['State'].get('Running') is False
            except Exception:
                # The held identity remains unknown. Startup/readiness can
                # observe it again, and no dispose can remove this shell.
                pass

    def start_stopped(self,session,*,admission=None,local=False,fallback_model=None):
        from .admission import check
        from .workspace import value_get, verify_stopped_history
        from .codex import CodexSession
        with self.lock,session.metadata_lock:
            if session.phase!='stopped':raise ValueError('workspace_busy')
            labels=session.image_labels()
            if local:
                if admission is None:raise ValueError('admission_required')
                if check(session,admission)['mode']=='switching':raise ValueError('mode_switching')
                self.require_local_restore(session,labels,fallback_model)
            retained=value_get(session,'retainedShell')
            try:
                if retained:self.verify_retained(session)
                else:
                    actual=self.inspect(session)
                    if actual['State'].get('Running') is not False:raise ValueError('workspace_stop_unverified')
            except Exception as error:
                self.preserve_resume_failure(session,'workspace_resume_identity_unknown')
                raise ValueError('workspace_resume_identity_unknown') from error
            if retained and len(self.managed_containers())>=self.limits['maxSessions']:
                raise ValueError('session_limit')
            try:history=session.verify_stopped_history() if isinstance(session,CodexSession) else verify_stopped_history(session)
            except Exception as error:
                self.preserve_resume_failure(session,'workspace_resume_history_unknown')
                raise ValueError('workspace_resume_history_unknown') from error
            with session.lock:
                session.phase='creating';session.gateway=None;session.revoked=True
                self.save_session(session)
            try:
                if retained:
                    self.docker_command(self.container_args(session))
                    self.inspect(session)
                    self.save_session(session)
                    if self.volume_sha256(session)!=retained['volumeSha256'] or self.volume_users(session)!=[session.container_id]:
                        raise ValueError('retained_workspace_volume_changed')
                session.start(labels,history)
                if local:session.restore_local(admission,fallback_model)
                if session.phase!='creating':raise ValueError('workspace_resume_start_unknown')
                with self.ledger.lock,self.ledger.db:
                    session.phase='idle';session.last_activity=time.monotonic()
                    self._save_session(session)
                    if retained:self.ledger.db.execute("DELETE FROM workspace_values WHERE workspace=? AND name='retainedShell'",(session.key,))
            except Exception as error:
                self.preserve_resume_failure(session,'workspace_resume_unknown',stop=True)
                raise ValueError('workspace_resume_unknown') from error

    def create(self,job):
        from .workspace import value_get, value_set
        key=workspace_key(job)
        engine=job['payload'].get('engine','pi')
        if engine not in {'pi','codex'}:raise ValueError('invalid_engine')
        prewarm=bool(job['payload'].get('prewarm',False))
        manifest=version=None
        # Task brief item 4: at most one real wait for a racing prewarm
        # create to finish (<=45s), never an unbounded retry loop if that
        # prewarm itself somehow never resolves -- the second pass through
        # this loop always has already_waited=True, so a still-'creating'
        # session on that second pass falls through to the ordinary
        # session_unavailable rejection below instead of waiting again.
        already_waited=False
        while True:
            wait_event=None
            with self.lock:
                existing=self.sessions.get(key)
                if existing:
                    from .codex import CodexSession
                    if isinstance(existing,CodexSession)!=(engine=='codex'):raise ValueError('engine_mismatch')
                    if prewarm:
                        # Task brief item 4: prewarm=true on a session that
                        # already exists (any phase) is a pure no-op -- the
                        # environment this call would have built already
                        # exists or is already being built by an earlier
                        # call; never rebind, never touch skills/admission,
                        # just hand back the current snapshot.
                        return existing
                    if existing.phase=='creating' and getattr(existing,'prewarm_in_progress',False) and not already_waited:
                        # Task brief item 4: a real (non-prewarm) create()
                        # racing this session's own still-in-flight prewarm
                        # create waits *outside* self.lock (prewarm_in_progress
                        # is only ever true while that other thread still
                        # holds, or is about to re-acquire, this same lock)
                        # for at most 45s, then loops back to re-read
                        # `existing` under the lock exactly once more --
                        # never assumes which terminal phase the prewarm
                        # landed in.
                        wait_event=existing.prewarm_done
                    elif existing.phase=='creating' and getattr(existing,'prewarm_in_progress',False) and already_waited:
                        # Review suggestion: the 45s wait above already ran
                        # once and this exact prewarm is *still* 'creating'
                        # -- a real, transient timeout, distinct from every
                        # other 'session_unavailable' cause in the elif
                        # below (which covers genuinely busy/unknown/
                        # disposed/frozen/updating/reclaiming/freezing
                        # sessions a retry could never help). Raised as its
                        # own code so pi_transport.command/pi_worker.
                        # runner_dispatch can classify it as a known,
                        # retryable rejection instead of an unknown Runner
                        # outcome that would otherwise freeze the user's
                        # session over a prewarm that was simply still
                        # warming up.
                        raise ValueError('session_creating')
                    elif existing.phase in {'unknown','disposed','frozen','creating','updating','reclaiming','freezing'}:
                        if (existing.phase=='unknown' and not prewarm and existing.last_seq==0
                                and value_get(existing,'prewarmUnprompted') and not value_get(existing,'retainedShell')
                                and not value_get(existing,'reclaimIntent') and not value_get(existing,'resumeHold')):
                            # Task brief item 4 (narrow exception, documented
                            # here and nowhere else): a prewarm session whose
                            # own create never got as far as a real prompt
                            # (last_seq==0 -- prompt() is the only thing that
                            # ever advances last_seq past 0) and ended
                            # 'unknown' (its own create failed, or it was
                            # found unknown after a Runner restart) holds no
                            # imported file and no business-visible history
                            # at all. Ordinary "unknown is never taken over"
                            # stays the rule for every other session,
                            # including a prewarm session that ever reached a
                            # real prompt (last_seq>0) or that is itself still
                            # 'creating' with no result yet (the branch
                            # above, not this one) -- this is the one
                            # narrowly-scoped case where discarding and
                            # rebuilding on the *same* workspace_key is safe.
                            self._discard_unknown_prewarm_and_rebuild(existing)
                            existing=None
                        else:
                            raise ValueError('session_unavailable')
                    if existing and wait_event is None:
                        if existing.phase=='stopped':self.start_stopped(existing)
                        if existing.active and existing.active['operationId']!=job['operationId'] and existing.phase in {'dispatching','accepted','running','settling'}:raise ValueError('session_busy')
                        if not isinstance(existing,CodexSession):
                            selected=job['payload'].get('skillIds',[s['id'] for s in existing.skills])
                            version=job['payload'].get('skillVersion',getattr(existing,'skill_version','1.0.0'))
                            self.update_skills(existing,version,selected)
                        existing.bind(job['payload']['gateway'],job['payload'].get('model'),job['payload'].get('admission'))
                        if value_get(existing,'prewarmUnprompted'):
                            # Task brief item 4: the first real prompt's own
                            # create() clears the durable prewarm marker --
                            # from this point on the session is an ordinary
                            # environment for every idle/reclaim/cleanup
                            # purpose (monitor's own min(idleSeconds,600) and
                            # the unknown-prewarm-rebuild branch above both
                            # key off this same value).
                            value_set(existing,'prewarmUnprompted',False)
                        return existing
                if wait_event is None:
                    with self.ledger.lock:
                        previous=self.ledger.db.execute('SELECT identity,status,workspace,seq FROM sessions').fetchall()
                    for raw,status,old_key,old_seq in previous:
                        old=decode(raw)
                        if old_key==key:raise ValueError('persisted_workspace_unavailable')
                        if old['ownerId']==job['ownerId'] and old['conversationId']==job['conversationId'] and status not in {'disposed','frozen'}:
                            raise ValueError('unresolved_previous_session')
                    name=self.namespace+'-'+key[:32];volume=name+'-workspace'
                    if self.container_exists(name):raise ValueError('unregistered_workspace_container')
                    # Task brief item 4: a prewarm create reserves capacity as
                    # if maxSessions were one smaller, so a real session
                    # created moments later (while this prewarm shell is
                    # still occupying a slot) is never the one capacity turns
                    # away -- it never reclaims another idle session to make
                    # room for itself the way _create_with_reclaim_retry's
                    # own signed capacity retry does for a real prompt.
                    reserve_limit=max(self.limits['maxSessions']-1,1) if prewarm else self.limits['maxSessions']
                    if len(self.managed_containers())>=reserve_limit:raise ValueError('session_limit')
                    if engine=='codex':
                        from .codex import CodexSession, set_engine_for_session
                        session=CodexSession(self,job,name,volume,[])
                        image_labels=session.image_labels()
                        if image_labels.get('teruisi.pi.codex') is None:raise ValueError('workspace_codex_image_required')
                    else:
                        session=Session(self,job,name,volume,[])
                        image_labels=session.image_labels()
                    if prewarm:session.prewarm_in_progress=True
                    labels=['--label','teruisi.pi.namespace='+self.namespace,'--label','teruisi.pi.workspace='+key]
                    known=self.docker_command(['volume','ls','-q','--filter','name=^'+volume+'$']).strip()
                    if known:
                        meta=decode(self.docker_command(['volume','inspect',volume],maximum=64000))[0]
                        if meta.get('Labels',{}).get('teruisi.pi.workspace')!=key or meta.get('Labels',{}).get('teruisi.pi.namespace')!=self.namespace:raise ValueError('volume_owner_mismatch')
                    else:self.docker_command(['volume','create',*labels,volume])
                    if engine=='codex':
                        session.skill_version='1.0.0'
                    else:
                        version=job['payload'].get('skillVersion','1.0.0')
                        manifest=self.skill_bundles.get(version)
                        if not manifest:raise ValueError('skill_version_unavailable')
                        selected=job['payload'].get('skillIds',[s['id'] for s in manifest['skills']])
                        if not isinstance(selected,list) or len(set(selected))!=len(selected) or not set(selected).issubset({s['id'] for s in manifest['skills']}):raise ValueError('invalid_skill_selection')
                        session.skills=[s for s in manifest['skills'] if s['id'] in selected]
                        session.skill_version=version
                    from .admission import install
                    install(session,job['payload'].get('admission'))
                    self.sessions[key]=session;self.save_session(session)
                    if prewarm:
                        # Set *before* the container exists, not only on
                        # success: a broker crash here persists a 'creating'
                        # row that Ledger.__init__ turns into 'unknown' on
                        # restart with last_seq still 0 (prompt() is the
                        # only thing that ever advances it) -- without this
                        # early marker, that crashed-and-unknown row would
                        # fail the real first prompt's own create() instead
                        # of qualifying for the narrow discard-and-rebuild
                        # exception above, turning a missed backend
                        # optimization into a frozen session for the user's
                        # very first real message.
                        value_set(session,'prewarmUnprompted',True)
                    if engine=='codex':set_engine_for_session(session,'codex')
                    try:
                        # Serialize allocation with shell removal and reconstruction.
                        self.docker_command(self.container_args(session))
                        self.inspect(session)
                        self.save_session(session)
                    except Exception:
                        session.fail('session_create_unknown')
                        session.prewarm_done.set()
                        raise
            if wait_event is not None:
                # Outside self.lock: the prewarm create's own thread needs
                # this lock back to finish (success or failure) and set the
                # event. 45s matches the task brief; a timeout here is not a
                # failure of this call -- it just loops back and re-reads
                # `existing` under the lock, which raises session_busy/
                # session_unavailable the same way an ordinary still-busy
                # session would if the prewarm is somehow still not done.
                wait_event.wait(45)
                already_waited=True
                continue
            break
        try:
            # Start Pi first; get_state proves real process readiness. Manifest
            # is read only from the immutable image, not an application path.
            # Codex sessions have no manifest/RPC handshake to probe here --
            # start() itself (CodexSession.start, contract 3.2) is the only
            # readiness proof for that engine.
            session.start(image_labels)
            if engine!='codex':
                actual=validate_manifest(self.transfer(session,{'action':'manifest','version':version}))
                if actual!=manifest:raise ValueError('image_skill_bundle_changed')
            if prewarm:
                # Review fix (race): session.start() above ran entirely
                # outside self.lock -- a scope-change dispose racing this
                # exact prewarm (Django's own rotate_root_environment path,
                # reached through a real create()'s own `dispose` command
                # against this same in-memory Session) could already have
                # set phase='disposed', removed the container and popped
                # this key out of self.sessions while start() was still
                # running. Re-checked under lock before ever persisting
                # 'idle': if that happened, this prewarm lost the race and
                # must not resurrect a ledger row claiming an idle,
                # container-backed session that no longer exists.
                with self.lock:
                    if self.sessions.get(key) is not session or session.phase=='disposed':
                        if session.container_id:
                            try:self.docker_command(['rm','--force',session.container_id])
                            except Exception:pass
                        return session
                    session.phase='idle';session.last_activity=time.monotonic()
                    # Task brief item 4: prewarm never binds a gateway/model
                    # -- it exists purely so the container/process is
                    # already warm by the time a real prompt's own create()
                    # (the `existing` branch above) calls bind() for the
                    # first time. prewarmUnprompted was already persisted
                    # before the container was created (see the comment at
                    # that call) -- not set again here.
                    self.save_session(session)
                return session
            session.bind(job['payload']['gateway'],job['payload'].get('model'))
            session.phase='idle';session.last_activity=time.monotonic()
            self.save_session(session)
            return session
        except Exception as error:
            session.fail('session_create_unknown')
            raise ValueError('session_create_unknown') from error
        finally:
            if prewarm:
                session.prewarm_in_progress=False
                session.prewarm_done.set()

    def _discard_unknown_prewarm_and_rebuild(self,session):
        """Task brief item 4's narrow exception: remove by exact container
        *name* (review fix: never only by the possibly-empty container_id --
        a crash between a real `docker create` returning an id and this
        broker ever persisting it leaves container_id empty in the ledger
        row while a same-named container still exists on the host; removing
        only by id in that case would skip the real container entirely and
        then delete the ledger row anyway, leaving an orphaned same-named
        container that makes the rebuilt session's own `docker create`
        collide with 'unregistered_workspace_container') and prove absence
        by both id and name before letting create() build a brand-new
        Session object for the same workspace_key. The volume is never
        removed (still labeled for this same key/namespace) -- the new
        Session reuses it the same way an ordinary first create() would
        find and adopt an existing, correctly-labeled empty volume.

        Review fix (item 6): also resolves this prewarm's own stale
        `commands` ledger row(s) for this exact workspace key. Ledger.
        reserve()/finish() key `commands` by (operation, command) but also
        stamp the *workspace* column -- a prewarm `create` that reserved a
        row and then failed leaves it 'unknown' there, keyed to the old
        (now-discarded) prewarm operationId but still carrying this same
        workspace key. workspace_unresolved()'s own query 7 matches on
        workspace OR operation OR an operation that ever emitted an event
        for this workspace -- untouched, that stale row would make
        workspace_unresolved() (and therefore wake/reclaim/upgrade) see
        this *rebuilt* session as permanently busy forever, even though it
        is a brand-new Session with no relationship to that old attempt
        beyond sharing a workspace_key. Marked 'discarded' (not deleted --
        ledger rows stay audit evidence per this module's own convention
        elsewhere), which satisfies every workspace_unresolved() exclusion
        list it could otherwise match (not 'dispatching'/'unknown').

        Only ever called with self.lock already held (create()'s own
        'unknown' branch above), and only after that caller has already
        checked last_seq==0, prewarmUnprompted, and the absence of every
        retained/reclaim/resume marker -- this function re-verifies none of
        that itself; it only performs the removal and bookkeeping.
        """
        container_id=session.container_id
        if container_id:
            self.docker_command(['rm','--force',container_id])
        if self.container_exists(session.container) or (container_id and self.container_exists(container_id,by_id=True)):
            # One more attempt by exact name, covering the empty-container_id
            # case above where nothing was removed by id at all.
            self.docker_command(['rm','--force',session.container])
        if self.container_exists(session.container) or (container_id and self.container_exists(container_id,by_id=True)):
            # Verification failed: leave the ledger row exactly as it
            # was (still 'unknown') and fail closed like any other
            # unverified cleanup elsewhere in this module -- the
            # caller's own ValueError('session_unavailable') path is
            # not reached; this raises instead, which create() lets
            # propagate as session_create_unknown via its own except.
            raise ValueError('session_create_unknown')
        with self.ledger.lock,self.ledger.db:
            self.ledger.db.execute("UPDATE commands SET status='discarded' WHERE workspace=? AND status IN ('dispatching','unknown')",(session.key,))
            self.ledger.db.execute('DELETE FROM sessions WHERE workspace=?',(session.key,))
            self.ledger.db.execute("DELETE FROM workspace_values WHERE workspace=? AND name IN ('prewarmUnprompted','retainedShell','reclaimIntent','resumeHold')",(session.key,))
        self.sessions.pop(session.key,None)

    def update_skills(self,session,version,selected,force=False):
        with session.metadata_lock:
            return self._update_skills(session,version,selected,force)

    def _update_skills(self,session,version,selected,force=False):
        if session.phase not in {'idle','settled','handled','aborted','failed'}:raise ValueError('skill_update_while_busy')
        manifest=self.skill_bundles.get(version)
        if not manifest:raise ValueError('skill_version_unavailable')
        if validate_manifest(self.transfer(session,{'action':'manifest','version':version}))!=manifest:raise ValueError('image_skill_bundle_changed')
        if not isinstance(selected,list) or len(set(selected))!=len(selected) or not set(selected).issubset({s['id'] for s in manifest['skills']}):raise ValueError('invalid_skill_selection')
        if not force and version==getattr(session,'skill_version','1.0.0') and set(selected)=={s['id'] for s in session.skills}:return
        if self.workspace_active(session) and not force:raise ValueError('skill_update_while_busy')
        if any(t.status in {'starting','running'} for t in session.terminals.values()) or getattr(session,'bash_control',None):raise ValueError('skill_update_while_busy')
        if set(self.process_inventory(session))-set(getattr(session,'baseline_processes',[])):raise ValueError('skill_update_while_busy')
        # Restarting the same approved model must restore its last verified
        # actual level, not reinterpret the fresh Pi process's default level.
        prior_level=getattr(session,'pi_state',{}).get('thinkingLevel')
        prior_supported=getattr(session,'provider_thinking_levels',None)
        metadata={**session.model} if getattr(session,'model',None) else None
        if metadata is not None and prior_supported is not None:
            if prior_level not in prior_supported:raise ValueError('thinking_level_restore_unverified')
            metadata={**metadata,'supportedThinkingLevels':list(prior_supported),'thinkingLevel':prior_level}
        with session.lock:
            if session.phase not in {'idle','settled','handled','aborted','failed'}:raise ValueError('skill_update_while_busy')
            session.phase='updating'
            old,session.proc=session.proc,None
        old.stdin.close()
        try:old.wait(timeout=15)
        except subprocess.TimeoutExpired as error:
            session.fail('skill_restart_unknown');raise ValueError('skill_restart_unknown') from error
        session.skills=[s for s in manifest['skills'] if s['id'] in selected]
        session.skill_version=version
        self.save_session(session)
        session.start()
        if getattr(session,'local_restore_protocol',False) and metadata is not None:
            from .admission import check
            session.restore_local(check(session))
        elif session.gateway and metadata is not None:
            session.bind(session.gateway,metadata)
        session.phase='idle'

    def _resolve_unknown_prewarm_dispose(self,job):
        """Review fix round 5 (R1), extended round 6 (F1/F2): Ledger.
        reserve()'s own unconditional "status in {unknown,dispatching} ->
        operation_unknown" gate (its own docstring/call site in execute(),
        below) would otherwise reject *any* retry of a dispose whose own
        ledger row went 'unknown' (this broker crashing/restarting
        mid-dispose, or any other command-layer exception between the
        ledger marking 'dispatching' and ever reaching 'complete'/
        'rejected') -- including Django's own narrow, documented retry for
        exactly this shape (pi_worker._resolve_stuck_prewarm_cleanup_
        dispose, backend/ai_assistant). Without this, that retry always
        got operation_unknown back before ever reaching execute()'s own
        session/session_unavailable dispatch logic, and the user's real
        first prompt still froze.

        Round 6 correction (F1): round 5's own version of this exception
        only ever checked self.sessions.get(key) -- the in-memory Session
        registry -- so it never fired at all for the one case it was
        actually meant to also cover: the Runner itself restarting mid-
        dispose. dispose's own command branch (below) sets phase=
        'disposed' and persists that *before* its own `rm --force`, and
        rebuild_unknown_references()'s own two passes (this class, above)
        never load a 'disposed' row back into self.sessions at all (its
        first pass only visits rows whose container still exists in
        managed_containers(), and a disposed row's container is usually
        already gone; its second pass only adopts 'stopped'/'unknown').
        So after a restart, self.sessions.get(key) is always None for a
        workspace that was already disposed (or marked unknown) before
        the crash, and the round 5 exception could never reach it.

        Fixed by falling back to the *persisted* ledger `sessions` row
        (and workspace_values) directly -- by raw columns, never requiring
        a live Session object -- whenever no in-memory session exists.
        Narrowly re-opens *only* a dispose whose cached `commands` row is
        already 'unknown' AND whose workspace (live or persisted) is an
        unprompted prewarm: workspace_values still carries
        prewarmUnprompted, and last_seq==0.

        IMPORTANT -- last_seq==0 alone is not, on its own, proof that the
        environment carries no business-visible state: workspace controls
        such as file_write/terminal_create/bash never advance last_seq at
        all (only a real `prompt` command does -- control() dispatches are
        a completely separate code path in workspace.py). This exception
        is safe here only because of a Django-side invariant this function
        relies on and never re-verifies on its own: pi_worker.
        cleanup_idle_unprompted_prewarm_sessions (the only caller whose
        own retry, pi_worker._resolve_stuck_prewarm_cleanup_dispose, ever
        exercises this exact path) only ever selects a session for
        disposal when its current generation carries no PiFile, no
        PiControl, and no initialized PiWorkspace row at all, and bumps
        that session's own generation to a new value in the *same*
        transaction that admits it for disposal -- so by the time any
        dispose (first attempt or this retry) ever reaches the Runner for
        that operation, Django itself has already durably recorded that
        this exact generation was never touched by any workspace control
        either. last_seq==0 here is read only as the Runner-side half of
        that same already-established fact (a real prompt never ran),
        not as independent proof on its own.

        When the container (verified by persisted name and id, not only
        whichever happens to still be known) cannot be confirmed absent --
        rm --force itself fails, or the container still exists afterwards
        -- this leaves the ledger row exactly as it was and lets
        Ledger.reserve() fail closed with operation_unknown, same as
        before this fix for a genuinely unresolved case.

        Entirely a no-op (changes nothing, raises nothing) for every
        other shape: no cached dispose row, a cached row that is not
        'unknown', no persisted workspace_values match, or a workspace
        that ever had a real prompt (last_seq>0, live or persisted).
        """
        from .workspace import value_get
        key=workspace_key(job)
        # Round 6 (F2): the whole check-verify-resolve sequence now runs
        # under self.lock (the same broker-wide lock the ordinary dispose
        # command branch below already holds across its own docker_command
        # calls, not ledger.lock, which is reserved for brief SQLite-only
        # critical sections) -- never two separate ledger.lock acquisitions
        # racing an unguarded window between a check and a write.
        with self.lock:
            with self.ledger.lock:
                cached=self.ledger.db.execute(
                    'SELECT status FROM commands WHERE operation=? AND command=?',(job['operationId'],'dispose')).fetchone()
            if not cached or cached[0]!='unknown':
                return
            session=self.sessions.get(key)
            if session is not None:
                last_seq,prewarm_unprompted=session.last_seq,value_get(session,'prewarmUnprompted')
                container_name,container_id=session.container,session.container_id
            else:
                with self.ledger.lock:
                    row=self.ledger.db.execute(
                        'SELECT container,status,seq,container_id FROM sessions WHERE workspace=?',(key,)).fetchone()
                    prewarm_value=self.ledger.db.execute(
                        "SELECT value FROM workspace_values WHERE workspace=? AND name='prewarmUnprompted'",(key,)).fetchone()
                if row is None or row[1] not in {'disposed','unknown'}:
                    return
                container_name,last_seq,container_id=row[0],row[2],row[3]
                prewarm_unprompted=decode(prewarm_value[0]) if prewarm_value else False
            if last_seq!=0 or not prewarm_unprompted:
                return
            if container_id and self.container_exists(container_id,by_id=True) or self.container_exists(container_name):
                try:
                    self.docker_command(['rm','--force',container_name])
                except Exception:
                    return
                if self.container_exists(container_name) or (container_id and self.container_exists(container_id,by_id=True)):
                    # Verification failed: leave the stuck row exactly as
                    # it was and let Ledger.reserve() fail closed below.
                    return
            with self.ledger.lock,self.ledger.db:
                self.ledger.db.execute(
                    "UPDATE commands SET status='discarded' WHERE operation=? AND command=? AND status='unknown'",(job['operationId'],'dispose'))
            # Round 6 (F2): kept as an audit row (ledger.event's own INSERT),
            # never a bare DELETE -- records that the first dispose attempt
            # for this exact operation ended unknown and was re-run under
            # the narrow prewarm exception above, same as every other
            # control-plane outcome this module already records this way.
            # Ledger.event() only ever reads `session.key` off its first
            # argument when `job` (its own third argument) is supplied
            # explicitly, as it is here -- a bare SimpleNamespace carrying
            # just that one attribute is enough, no live Session required.
            from types import SimpleNamespace as _EventSessionStandIn
            self.ledger.event(_EventSessionStandIn(key=key), {'type':'prewarm_cleanup_dispose_unknown_rerun'}, job=job)

    def execute(self,job):
        validate_command(job)
        command,payload=job['command'],job['payload']
        if getattr(self,'closing',False) and command in {'create','prompt','skills'}:raise ValueError('runner_stopping')
        if command == 'artifact':
            # Per-chunk operations are idempotent by offset + digest. Never
            # cache payloads under the turn-wide command ledger key.
            from .artifacts import dispatch
            return dispatch(self, job)
        if command=='workspace':
            from .workspace import dispatch
            session=self.sessions.get(workspace_key(job))
            if session is None:raise ValueError('session_unavailable')
            if job['seq']<session.last_seq:raise ValueError('stale_sequence')
            return dispatch(session,job)
        if command=='dispose':
            self._resolve_unknown_prewarm_dispose(job)
        if command not in {'state','gateway_response'}:
            cached=self.ledger.reserve(job)
            if cached is not None:
                if cached.get('error'):raise ValueError(cached['error'])
                return cached
        try:
            key=workspace_key(job)
            if command=='create':session=self.create(job)
            else:
                session=self.sessions.get(key)
                if session is None:raise ValueError('session_unavailable')
                if session.active and session.active['operationId']!=job['operationId'] and command not in {'skills','dispose','prompt'}:raise ValueError('operation_mismatch')
            if command=='prompt':
                if 'artifactProtocol' in payload and (payload['artifactProtocol'] != 2 or getattr(session, 'artifact_protocol', None) != 2):
                    raise ValueError('invalid_prompt')
                if set(payload)-{'message','gateway','files','skillIds','skillVersion','model','timeoutMs','admission','artifactProtocol'} or not isinstance(payload.get('message'),str) or not 1<=len(payload['message'].encode())<=262144:raise ValueError('invalid_prompt')
                timeout=payload.get('timeoutMs')
                if type(timeout) is not int or not 1<=timeout<=9007199254740991:raise ValueError('operation_timeout_required')
                if payload['message'].lstrip().startswith(('/runner-bind','/runner-restore','/reload')):raise ValueError('reserved_command')
                from .admission import install, check
                install(session,payload.get('admission'))
                if check(session)['mode']=='switching':raise ValueError('mode_switching')
                from .workspace import apply_pending
                with session.metadata_lock:
                    apply_pending(session)
                    with session.lock:
                        if session.phase not in {'idle','settled','handled','aborted','failed'}:raise ValueError('session_busy_or_unknown')
                        if job['seq']<=session.last_seq:raise ValueError('stale_sequence')
                        session.phase='dispatching';session.error=None;session.files=[];session.revoked=False
                        session.last_activity=time.monotonic()
                        session.deadline=session.last_activity+timeout/1000
                        session.files_collected=False;session.terminal_receipt=None;session.settled_event_seq=None;session.prompt_response_seq=None
                        session.active=job;session.last_seq=job['seq']
                        # Persist the new operation fence before capability binding,
                        # file ingress, or any Pi command can have an effect.
                        self.save_session(session)
                session.bind(payload['gateway'],payload.get('model'),payload.get('admission'))
                if getattr(session, 'artifact_protocol', None) == 2:
                    from .artifacts import begin
                    imported = begin(session, job)
                else:
                    before=self.transfer(session,{'action':'export'})
                    session.before_files={f['fileName']:f['sha256'] for f in before['files']}
                    imported=self.transfer(session,{'action':'import','files':payload.get('files',[])})
                session.active=job;session.last_seq=job['seq'];self.save_session(session)
                session.begin_prompt(job,payload['message'])
                session.input_files=imported['files'];self.save_session(session)
            elif command=='gateway_response':
                if set(payload)!={'requestId','response'} or not isinstance(payload['response'],dict):raise ValueError('invalid_gateway_response')
                request_id=payload['requestId']
                digest=hashlib.sha256(encode(payload['response'])).hexdigest()
                with session.lock:
                    previous=session.gateway_completed.get(request_id)
                    if previous and previous!=digest:raise ValueError('gateway_response_changed')
                    if not previous:
                        pending=session.gateway_pending.get(request_id)
                        if not pending or session.revoked:raise ValueError('gateway_request_unavailable')
                        session.gateway_completed[request_id]=digest
                        pending['queue'].put(payload['response'])
            elif command=='abort':
                if not session.active or session.active['operationId']!=job['operationId']:raise ValueError('operation_mismatch')
                session.revoked=True
                with session.lock:
                    for pending in session.gateway_pending.values():
                        if pending['queue'].empty():pending['queue'].put({'error':'aborted'})
                from .codex import CodexSession
                if isinstance(session,CodexSession):
                    # Contract section 3.1: no Pi RPC exists to clear_queue or
                    # abort on a codex-bridge-v1 host. write({'t':'abort'})
                    # (codex-host.mjs's own abort handling) is the only signal;
                    # the terminal outcome is still turn_exit, not this write.
                    session.send_abort(job['operationId'])
                    self.ledger.event(session,{'type':'abort_response','success':True})
                else:
                    session.rpc('clear_queue',{})
                    from .workspace import cancel_queues
                    cancel_queues(session)
                    response=session.rpc('abort',{},timeout=20)
                    self.ledger.event(session,{'type':'abort_response','success':response.get('success') is True})
                    if not response.get('success'):session.fail('abort_unknown')
                # abort response confirms command handling only. The actual
                # agent_settled event remains the terminal completion evidence.
                self.save_session(session)
            elif command=='dispose':
                from .workspace import close_terminals,value_get
                with self.lock:
                    if value_get(session,'resumeHold') or value_get(session,'reclaimIntent'):
                        raise ValueError('workspace_preserved_for_recovery')
                    close_terminals(session)
                    retained=value_get(session,'retainedShell')
                    if retained:
                        if session.phase!='stopped':raise ValueError('retained_workspace_unavailable')
                        self.verify_retained(session)
                    session.frozen_workspace=session.phase in {'unknown','frozen','freezing'}
                    session.revoked=True;session.phase='disposed';self.save_session(session)
                    if not retained:
                        self.docker_command(['rm','--force',session.container])
                        if self.container_exists(session.container):raise ValueError('cleanup_unknown')
                    if session.proc:
                        session.proc.stdin.close();session.proc.wait(timeout=5)
                    # Volume retained with immutable owner/fence identity. It is never
                    # attached to a different generation, even after scope changes.
                    self.sessions.pop(key,None)
            elif command=='skills':
                if session.phase not in {'idle','settled','handled','aborted','failed'}:raise ValueError('skill_update_while_busy')
                if payload:
                    if set(payload)!={'skillVersion','skillIds'}:raise ValueError('invalid_skill_update')
                    self.update_skills(session,payload['skillVersion'],payload['skillIds'])
                    self.save_session(session)
            elif command=='ack':
                if session.phase not in {'settled','handled','aborted','failed'}:raise ValueError('operation_not_terminal')
                self.ledger.event(session,{'type':'operation_handled','terminalStatus':session.phase})
            result={**{k:job[k] for k in IDENTITY},**session.snapshot(payload.get('afterEventSeq',0) if command=='state' else 0,job['operationId']),'skills':session.skills,'inputFiles':getattr(session,'input_files',[])}
            if command == 'create' and getattr(session, 'artifact_protocol', None) == 2:
                session.artifact_admission = {k: job[k] for k in IDENTITY}
                result['artifactProtocol'] = 2
            if command not in {'state','gateway_response'}:self.ledger.finish(job,result)
            return result
        except Exception as error:
            rejected={'session_busy','session_busy_or_unknown','skill_update_while_busy','stale_sequence','operation_mismatch','operation_not_terminal',
                      'invalid_prompt','reserved_command','invalid_skill_update','invalid_skill_selection','session_limit','session_unavailable',
                      'session_creating',  # Review suggestion: a real create's 45s wait on a racing prewarm timed out -- known, retryable.
                      'unresolved_previous_session','invalid_gateway_response','gateway_request_unavailable','gateway_response_changed',
                      'admission_required','invalid_admission','stale_admission','admission_epoch_changed','admission_root_changed','plan_execution_forbidden','mode_switching','workspace_native_image_upgrade_required'}
            known=isinstance(error,ValueError) and str(error) in rejected
            if command not in {'state','gateway_response'}:
                self.ledger.finish(job,{'error':str(error) if known else 'command_outcome_unknown'},'rejected' if known else 'unknown')
                if not known and locals().get('session') is not None:session.fail('command_outcome_unknown')
            raise

    def health(self):
        from .install_linux import source_digest
        self.preflight()
        with self.ledger.lock:
            unknown=self.ledger.db.execute("SELECT workspace,identity,container,volume,container_id,image FROM sessions WHERE status='unknown'").fetchall()
        safe=unsafe=0
        for key,raw,name,volume,saved_id,saved_image in unknown:
            try:
                identity=decode(raw)
                from .upgrade_linux import retained_reference
                if key!=workspace_key(identity) or (name!=self.namespace+'-'+key[:32] and not retained_reference(self,name,saved_id)):raise ValueError('unknown_binding_changed')
                present=self.docker_command(['ps','-aq','--filter','name=^/'+name+'$']).strip()
                if not present:
                    # Exact absence is safe for stopping the broker, not evidence
                    # that the original model request had no effect.
                    if saved_id and self.docker_command(['ps','-aq','--filter','id='+saved_id]).strip():raise ValueError('unknown_container_renamed')
                    safe+=1;continue
                reference=Session(self,identity,name,volume,[]);reference.container_id=saved_id
                from .workspace import value_get
                if saved_id is None and value_get(reference,'retainedShell'):raise ValueError('retained_shell_identity_unknown')
                reference.image=saved_image or self.image
                actual=self.inspect(reference)
                if actual.get('State',{}).get('Running') is not False:raise ValueError('unknown_still_running')
                safe+=1
            except Exception:unsafe+=1
        from .codex import CodexSession
        return {'version':1,'image':self.image,'sourceSha256':source_digest(),'namespace':self.namespace,
            # Release-order safety (backend-driven pre-warm): advertises that
            # this Runner's own create() understands payload.prewarm (and
            # never requires payload.gateway for a prewarm create). Django's
            # execute_prewarm (ai_assistant/pi_worker.py) checks this exact
            # field before ever dispatching an environment:prewarm create,
            # so a combined release that deploys new Django ahead of a Runner
            # upgrade (tools/publish-prepared-main.mjs's own apply order --
            # DeployApp before UpgradePi) never sends prewarm:true to an old
            # Runner that would otherwise crash on job['payload']['gateway']
            # and leave the workspace stuck 'unknown' for the user's real
            # first prompt. An old Runner's health() response has no
            # 'capabilities' key at all, which the capability check below
            # treats the same as 'prewarm' being absent.
            'capabilities':['prewarm'],
            'activeCount':sum(s.phase in {'dispatching','accepted','running','settling','creating','updating','freezing','reclaiming'} or self.workspace_active(s) for s in self.sessions.values()),
            'unresolvedCount':len(unknown),'unsafeUnknownCount':unsafe,'unknownStoppedVerifiedCount':safe,'closing':getattr(self,'closing',False),
            # Contract 3.1/7.3 (user decision): PreparePiUpgrade reads this
            # ordinary JSON field to build its Chinese message *before*
            # calling prepare(), which independently re-checks the same
            # condition (runtime_upgrade.blocked_codex_sessions) straight
            # from the old release's ledger and is the actual enforcement
            # -- this field is advisory/UX only, never the gate itself.
            'codexOpenSessionCount':sum(isinstance(s,CodexSession) and s.phase not in {'disposed','frozen'} for s in self.sessions.values())}

    def shutdown(self):
        self.closing=True;self.stop_monitor.set()
        waiting=[]
        for session in list(self.sessions.values()):
            if session.phase not in {'idle','settled','handled','aborted','failed'}:continue
            from .workspace import close_terminals,record_stop_history
            from .codex import CodexSession
            close_terminals(session)
            if session.proc:
                try:session.record_stop_history() if isinstance(session,CodexSession) else record_stop_history(session)
                except Exception:
                    session.fail('shutdown_history_unknown');continue
                with session.lock:old,session.proc=session.proc,None
                if old:old.stdin.close();waiting.append((session,old))
        deadline=time.monotonic()+20
        for session,proc in waiting:
            try:
                proc.wait(timeout=max(.1,deadline-time.monotonic()))
                session.phase='stopped';self.save_session(session)
            except Exception:session.fail('shutdown_unknown')


class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.0'
    def log_message(self,*_):pass
    def do_POST(self):
        authenticated=False;broker=self.server.broker
        nonce,stamp=self.headers.get('X-Nonce',''),self.headers.get('X-Timestamp','')
        try:
            self.connection.settimeout(5)
            if self.path not in {PATH,HEALTH_PATH} or self.headers.get('Transfer-Encoding'):raise ValueError('invalid_path')
            length=int(self.headers.get('Content-Length','0'))
            if not 1<=length<=MAX_REQUEST:raise ValueError('request_limit')
            raw=self.rfile.read(length)
            if len(raw)!=length:raise ValueError('incomplete_request')
            if not hmac.compare_digest(self.headers.get('X-Signature',''),signature(broker.key,stamp,nonce,raw,path=self.path)):raise ValueError('invalid_signature')
            broker.ledger.nonce(nonce,stamp);authenticated=True
            decoded=decode(raw)
            if self.path==HEALTH_PATH:
                if not isinstance(decoded,dict) or decoded:raise ValueError('invalid_health_request')
                result=broker.health()
            else:result=broker.execute(decoded)
            status=200
        except Exception as error:
            # Codes only; no exception strings that may include secrets, paths,
            # provider errors or raw content are sent to logs/the client.
            code=str(error)
            if not re.fullmatch(r'[a-z_]{1,64}',code):code='runner_failed_closed'
            result={'error':code};status=400 if authenticated else 401
        raw=encode(result)
        if len(raw)>MAX_RESPONSE:raw=b'{"error":"response_limit"}';status=400
        self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(raw)))
        if authenticated:self.send_header('X-Signature',signature(broker.key,stamp,nonce,raw,direction='response',path=self.path))
        self.end_headers();self.wfile.write(raw)


def main():
    from .native_isolation import PROFILE, native_port
    parser=argparse.ArgumentParser();parser.add_argument('--config',required=True);parser.add_argument('--port',type=int,default=native_port(PORT))
    args=parser.parse_args()
    if PROFILE and args.port != native_port(PORT):raise ValueError('isolated_port_binding_changed')
    if not 1024<=args.port<=65535:raise ValueError('invalid_port')
    broker=Broker(decode(private(args.config).read_bytes()))
    server=ThreadingHTTPServer(('127.0.0.1',args.port),Handler);server.broker=broker
    def stop(*_):threading.Thread(target=server.shutdown,daemon=True).start()
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    try:server.serve_forever(poll_interval=0.5)
    finally:broker.shutdown();server.server_close()


if __name__=='__main__':main()
