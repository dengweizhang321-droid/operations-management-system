import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {createHash} from 'node:crypto';
import {firstMaintenancePredecessor as k,assertFirstMaintenanceContinuation,continueFirstMaintenance,isFirstMaintenancePredecessor,assertMaintenanceControllerGeneration,piNativeCandidateDjangoScriptSha256,aDescendantCreationGuardDjangoScriptSha256,sales154SchemaAdditionDjangoScriptSha256,batchedStatusEnumerationDjangoScriptSha256,workflowAutomationSchemaAdditionDjangoScriptSha256,bWorkerJsonFailureCauseScriptSha256,piNativeCandidateControllerSha256} from '../tools/manual-maintenance-continuation.mjs';
import {publishPreparedMain} from '../tools/publish-prepared-main.mjs';
import {aiTaskFeedbackCandidatesDjangoScriptSha256,aiUnifiedTasksDjangoScriptSha256} from '../tools/manual-maintenance-continuation.mjs';
import {readinessCopyControllerPair,pandasRotationControllerPair} from '../tools/manual-maintenance-continuation.mjs';
import {releaseChainTripleFixDjangoScriptSha256,releaseChainTripleFixWorkerScriptSha256,workerStopExitingProcessWorkerScriptSha256,dingTalkObserverRetryWorkerScriptSha256,dingTalkObserverRetryBudgetWorkerScriptSha256,portProbeToleranceWorkerScriptSha256,nativePiResumeAfterMaintenancePhase1Predecessor,djangoSupervisorRelaunchDjangoScriptSha256,opsQueryIndexDjangoScriptSha256,processPriorityNormalizeDjangoScriptSha256,salesSubdivisionEditsDjangoScriptSha256,aiScheduleThinkingCsSwitchDjangoScriptSha256,aiWebSearchSettingsDjangoScriptSha256} from '../tools/manual-maintenance-continuation.mjs';
// Execute the actual pure adapter declaration without importing release-impact's
// TypeScript-dependent deployment analysis into this dependency-free fixture.
async function loadProductionCommandArguments(){
 const actual=(await fs.readFile(new URL('../tools/release-batch.mjs',import.meta.url),'utf8')).match(/export function productionCommandArguments\(executable, args\) \{[\s\S]*?\n\}/)?.[0];
 const canonical=(await fs.readFile(new URL('../tools/release-impact.mjs',import.meta.url),'utf8')).match(/export function canonical\(value\) \{[\s\S]*?\n\}/)?.[0];
 assert.ok(actual&&canonical,'Actual pure adapter declarations must remain available');
 return new Function('path',canonical.replace('export ','')+'\n'+actual.replace('export ','')+'\nreturn productionCommandArguments;')(path);
}
const execute=promisify(execFile),id='a'.repeat(32),hash='b'.repeat(64);
const expected={maintenanceId:id,requestSha256:hash,startedSha256:hash,admissionSha256:hash,originalFailureSha256:hash};
function snapshot(){return {version:'manual-maintenance-continuation-v1',...k,...expected,sourceBound:true,rotationOwnerBound:true,originalActorBound:true,originalActorExited:true,controlParticipants:[],fullNativeStopScopeVerified:true,workerStatus:{state:'stopped',releaseId:k.releaseId,manifestSha256:k.workerManifestSha256},workerReceiptAbsent:true,applicationProcesses:[],postgresPreservedReady:true,downstreamEffects:[],maintenance:{version:'teruisi-system-maintenance-v1',id,runtimeRoot:'D:\\teruisi-runtime\\django-sales',keepPostgres:true},drain:{version:'teruisi-automation-drain-v1',id,runtimeRoot:'D:\\teruisi-runtime\\django-sales',keepPostgres:true,phase:'requests'},pandasConfigured:true,pandas:{distribution:'TERUISI-Pandas',user:'teruisi-pandas',unit:'teruisi-pandas.service',activeState:'inactive',subState:'dead',mainPid:0,controlPid:0,containers:[]},durableCompleteCommit:false};}
test('finite old pair only; native Stop exit0 is not a precondition or inferred claim',()=>{
 assert.equal(isFirstMaintenancePredecessor({releaseId:k.releaseId,manifestSha256:k.workerManifestSha256},k.djangoManifestSha256),true);
 assert.equal(isFirstMaintenancePredecessor({releaseId:k.releaseId,manifestSha256:hash},k.djangoManifestSha256),false);
 const value=snapshot();assert.equal(assertFirstMaintenanceContinuation(value,expected),'enter-same-id-once');
 assert.equal(value.originalStopExitCode,undefined);
 value.maintenance.drainedStopped=true;assert.throws(()=>assertFirstMaintenanceContinuation(value,expected));
 value.durableCompleteCommit=true;assert.equal(assertFirstMaintenanceContinuation(value,expected),'coordinate-completed');
});
test('reviewed Django controller generations preserve historical exceptions and match current source',async()=>{
 // The current Pandas controller is only qualified as a pair. Historical
 // generations still stay registered; byte changes require a new review.
 const source=await fs.readFile(new URL('../tools/django-local-service.ps1',import.meta.url));
 assert.equal(createHash('sha256').update(source).digest('hex'),pandasRotationControllerPair.candidateDjangoSha256);
 assert.equal(pandasRotationControllerPair.installedDjangoSha256,aiUnifiedTasksDjangoScriptSha256);
 assert.ok(piNativeCandidateControllerSha256['django-local-service.ps1'].includes(aiUnifiedTasksDjangoScriptSha256));
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:aiUnifiedTasksDjangoScriptSha256,
  expected:pandasRotationControllerPair.candidateDjangoSha256,candidateSha:pandasRotationControllerPair.candidateDjangoSha256}),/不一致/);
 assert.equal(readinessCopyControllerPair.installedSha,workflowAutomationSchemaAdditionDjangoScriptSha256);
 assert.notEqual(workflowAutomationSchemaAdditionDjangoScriptSha256,batchedStatusEnumerationDjangoScriptSha256);
 assert.notEqual(batchedStatusEnumerationDjangoScriptSha256,sales154SchemaAdditionDjangoScriptSha256);
 assert.notEqual(sales154SchemaAdditionDjangoScriptSha256,aDescendantCreationGuardDjangoScriptSha256);
 assert.notEqual(aDescendantCreationGuardDjangoScriptSha256,piNativeCandidateDjangoScriptSha256);
 const installed='d884882af114840ff1b0061c57439556cfc6a8fd7d0a751896363dd59eecde5d';
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:installed,expected:piNativeCandidateDjangoScriptSha256,candidateSha:piNativeCandidateDjangoScriptSha256}));
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:installed,expected:piNativeCandidateDjangoScriptSha256,candidateSha:'e'.repeat(64)}),/不一致/);
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:installed,expected:piNativeCandidateDjangoScriptSha256,candidateSha:piNativeCandidateDjangoScriptSha256}),/不一致/);
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:piNativeCandidateDjangoScriptSha256,expected:piNativeCandidateDjangoScriptSha256,candidateSha:piNativeCandidateDjangoScriptSha256}));
});
test('A项: descendant CreationDate guard candidate is qualified; other names and bytes still fail closed',()=>{
 // The installed controller is the PiNative-era one currently in production
 // (D:\teruisi-runtime\django-sales\app\tools\django-local-service.ps1 at the
 // time of writing); the candidate adds only the two reused-PID guard lines.
 const installed=piNativeCandidateDjangoScriptSha256;
 const candidate=aDescendantCreationGuardDjangoScriptSha256;
 const pins=[...piNativeCandidateControllerSha256['django-local-service.ps1']];
 // Both generations stay registered: forward (install old, ship new) and
 // backward (install new, ship old) must both be admissible so a rollback of
 // this change is not blocked by its own qualification entry.
 assert.deepEqual(pins,[piNativeCandidateDjangoScriptSha256,candidate,sales154SchemaAdditionDjangoScriptSha256,batchedStatusEnumerationDjangoScriptSha256,workflowAutomationSchemaAdditionDjangoScriptSha256,aiTaskFeedbackCandidatesDjangoScriptSha256,aiUnifiedTasksDjangoScriptSha256,releaseChainTripleFixDjangoScriptSha256,djangoSupervisorRelaunchDjangoScriptSha256,opsQueryIndexDjangoScriptSha256,processPriorityNormalizeDjangoScriptSha256,salesSubdivisionEditsDjangoScriptSha256,aiScheduleThinkingCsSwitchDjangoScriptSha256,aiWebSearchSettingsDjangoScriptSha256]);
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:installed,expected:candidate,candidateSha:candidate}));
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:candidate,expected:piNativeCandidateDjangoScriptSha256,candidateSha:piNativeCandidateDjangoScriptSha256}));
 // An unqualified byte sequence for this controller still fails closed.
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:installed,expected:candidate,candidateSha:'b'.repeat(64)}),/实际原生控制器代际与候选不一致：django-local-service\.ps1/);
 // Qualification is per controller: this hash does not leak to other names.
 for(const name of ['worker-local-service.ps1','process-deadline.ps1'])
  assert.throws(()=>assertMaintenanceControllerGeneration({name,installedSha:installed,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：/);
});
test('Sales154: append exact qualification, retain old generation, and reject foreign or modified hashes',()=>{
 const old=aDescendantCreationGuardDjangoScriptSha256,candidate=sales154SchemaAdditionDjangoScriptSha256;
 assert.equal(old,'4ba1fcaf3cd1568a64098a9d2d32039f850ec2db1da4f81aa97fa3ab9530723a');
 assert.equal(candidate,'98028cb49195b7b145c74fdb5205e949e6152d065ce926265cd5773e8b00580b');
 assert.deepEqual([...piNativeCandidateControllerSha256['django-local-service.ps1']],[piNativeCandidateDjangoScriptSha256,old,candidate,batchedStatusEnumerationDjangoScriptSha256,workflowAutomationSchemaAdditionDjangoScriptSha256,aiTaskFeedbackCandidatesDjangoScriptSha256,aiUnifiedTasksDjangoScriptSha256,releaseChainTripleFixDjangoScriptSha256,djangoSupervisorRelaunchDjangoScriptSha256,opsQueryIndexDjangoScriptSha256,processPriorityNormalizeDjangoScriptSha256,salesSubdivisionEditsDjangoScriptSha256,aiScheduleThinkingCsSwitchDjangoScriptSha256,aiWebSearchSettingsDjangoScriptSha256]);
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:old,expected:candidate,candidateSha:candidate}));
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:candidate,expected:old,candidateSha:old}));
 const changed=candidate.slice(0,-1)+(candidate.endsWith('0')?'1':'0');
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:old,expected:changed,candidateSha:changed}),/不一致/);
 for(const name of ['worker-local-service.ps1','process-deadline.ps1','unknown.ps1'])
  assert.throws(()=>assertMaintenanceControllerGeneration({name,installedSha:old,expected:candidate,candidateSha:candidate}),/不一致/);
});
test('batched status enumeration: append exact qualification, retain Sales154, and reject foreign or modified hashes',()=>{
 // 94312406 (one batched Win32_Process enumeration for AggregateStatus) plus
 // 3cf4927f (wrap the whole if-expression in @() so a single-element array is
 // not unwrapped into a bare CimInstance). Both hashes are the registered
 // literals, not recomputed from the file, so a further controller edit fails
 // closed here until it is reviewed and qualified explicitly.
 const old=sales154SchemaAdditionDjangoScriptSha256,candidate=batchedStatusEnumerationDjangoScriptSha256;
 assert.equal(old,'98028cb49195b7b145c74fdb5205e949e6152d065ce926265cd5773e8b00580b');
 assert.equal(candidate,'fbb62792eb0962cb91b76b0045a08812d29de0dabb0ab9056ac9ce235d76bddb');
 assert.deepEqual([...piNativeCandidateControllerSha256['django-local-service.ps1']],[piNativeCandidateDjangoScriptSha256,aDescendantCreationGuardDjangoScriptSha256,old,candidate,workflowAutomationSchemaAdditionDjangoScriptSha256,aiTaskFeedbackCandidatesDjangoScriptSha256,aiUnifiedTasksDjangoScriptSha256,releaseChainTripleFixDjangoScriptSha256,djangoSupervisorRelaunchDjangoScriptSha256,opsQueryIndexDjangoScriptSha256,processPriorityNormalizeDjangoScriptSha256,salesSubdivisionEditsDjangoScriptSha256,aiScheduleThinkingCsSwitchDjangoScriptSha256,aiWebSearchSettingsDjangoScriptSha256]);
 // Forward adoption (Sales154 installed, ship this) and backward rollback
 // (this installed, ship Sales154) must both be admissible, so reverting this
 // change is never blocked by its own qualification entry.
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:old,expected:candidate,candidateSha:candidate}));
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:candidate,expected:old,candidateSha:old}));
 // Every older registered generation stays admissible against these bytes.
 for(const earlier of [piNativeCandidateDjangoScriptSha256,aDescendantCreationGuardDjangoScriptSha256])
  assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:candidate,expected:earlier,candidateSha:earlier}));
 // An unqualified byte sequence for this controller still fails closed.
 const changed=candidate.slice(0,-1)+(candidate.endsWith('0')?'1':'0');
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:old,expected:changed,candidateSha:changed}),/实际原生控制器代际与候选不一致：django-local-service\.ps1/);
 // Qualification stays per controller: this hash does not leak to other names.
 for(const name of ['worker-local-service.ps1','process-deadline.ps1','unknown.ps1'])
  assert.throws(()=>assertMaintenanceControllerGeneration({name,installedSha:old,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：/);
});

test('Workflow156: append exact qualification, retain every older generation, and reject foreign or modified hashes',()=>{
 // The twelfth generation's schema-addition admission branch plus its four
 // verifier modules in PrepareApp's copy list. Both hashes are the registered
 // literals, not recomputed from the file, so a further controller edit fails
 // closed here until it is reviewed and qualified explicitly.
 const old=batchedStatusEnumerationDjangoScriptSha256,candidate=workflowAutomationSchemaAdditionDjangoScriptSha256;
 assert.equal(old,'fbb62792eb0962cb91b76b0045a08812d29de0dabb0ab9056ac9ce235d76bddb');
 assert.equal(candidate,'af6b3b4242f0863296f018d3908ce9d9e93a1d8ec89565e299c7dba16e6e279c');
 assert.deepEqual([...piNativeCandidateControllerSha256['django-local-service.ps1']],[piNativeCandidateDjangoScriptSha256,aDescendantCreationGuardDjangoScriptSha256,sales154SchemaAdditionDjangoScriptSha256,old,candidate,aiTaskFeedbackCandidatesDjangoScriptSha256,aiUnifiedTasksDjangoScriptSha256,releaseChainTripleFixDjangoScriptSha256,djangoSupervisorRelaunchDjangoScriptSha256,opsQueryIndexDjangoScriptSha256,processPriorityNormalizeDjangoScriptSha256,salesSubdivisionEditsDjangoScriptSha256,aiScheduleThinkingCsSwitchDjangoScriptSha256,aiWebSearchSettingsDjangoScriptSha256]);
 // Forward adoption (batched-status installed, ship this) and backward
 // rollback (this installed, ship batched-status) must both be admissible, so
 // reverting this change is never blocked by its own qualification entry.
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:old,expected:candidate,candidateSha:candidate}));
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:candidate,expected:old,candidateSha:old}));
 // Every older registered generation stays admissible against these bytes.
 for(const earlier of [piNativeCandidateDjangoScriptSha256,aDescendantCreationGuardDjangoScriptSha256,sales154SchemaAdditionDjangoScriptSha256])
  assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:candidate,expected:earlier,candidateSha:earlier}));
 // An unqualified byte sequence for this controller still fails closed.
 const changed=candidate.slice(0,-1)+(candidate.endsWith('0')?'1':'0');
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:old,expected:changed,candidateSha:changed}),/实际原生控制器代际与候选不一致：django-local-service\.ps1/);
 // Qualification stays per controller: this hash does not leak to other names.
 for(const name of ['worker-local-service.ps1','process-deadline.ps1','unknown.ps1'])
  assert.throws(()=>assertMaintenanceControllerGeneration({name,installedSha:old,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：/);
});

test('B项: worker -Json failure-cause candidate is qualified; bytes match the repository controller',async()=>{
 // The repository worker controller must be exactly the registered B项 bytes,
 // so a further edit fails closed until re-qualified here.
 const source=await fs.readFile(new URL('../tools/worker-local-service.ps1',import.meta.url));
 assert.equal(createHash('sha256').update(source).digest('hex'),bWorkerJsonFailureCauseScriptSha256);
 const b1='83705551d9a9b2f3d2948d7b7eb8b41f3c6cfae5a8747949ffd8d6e3a4ee7058';
 const candidate=bWorkerJsonFailureCauseScriptSha256;
 assert.notEqual(candidate,b1);
 // Forward (install B1, ship B项) and backward (install B项, ship B1) adoption
 // must both pass so rolling this change back is not blocked by its own entry.
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:b1,expected:candidate,candidateSha:candidate}));
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:candidate,expected:b1,candidateSha:b1}));
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:b1,expected:candidate,candidateSha:'d'.repeat(64)}),/实际原生控制器代际与候选不一致：worker-local-service\.ps1/);
 // Qualification stays per controller: this hash does not leak to other names.
 for(const name of ['django-local-service.ps1','process-deadline.ps1'])
  assert.throws(()=>assertMaintenanceControllerGeneration({name,installedSha:b1,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：/);
});
test('S04a: A1-fixed candidate local-service is qualified against the installed 988810cf controller',()=>{
 // Exact witness bytes from the S04 refusal (FAILED-c8e0ea7a-…): the installed
 // controller shipped with 988810cf, the candidate controller with 559e64fd.
 const installed='c9e72fcc7d56282f7c5bcd5a56ee5c4f75005e74c2f23e0f229f4156496c6878';
 const candidate='65f057297208b32ac6d3c2e71a12016b1fd4afdc0ed7ea455fbda13181fffb61';
 assert.equal(piNativeCandidateDjangoScriptSha256,candidate);
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:installed,expected:candidate,candidateSha:candidate}));
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:installed,expected:candidate,candidateSha:'a'.repeat(64)}),/实际原生控制器代际与候选不一致：django-local-service\.ps1/);
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:installed,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：worker-local-service\.ps1/);
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'process-deadline.ps1',installedSha:installed,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：process-deadline\.ps1/);
});
test('S05a: B1 worker controller is qualified per controller; other names still fail closed',()=>{
 // Exact B1 (codex/start-timing-20261022, 2dd8f23f) worker controller bytes and
 // the installed controller shipped with 4059afea.
 const installed='112b091b610b09187110ba478cfff2280b30705dd21e185a8132e683414ec2bc';
 const candidate='83705551d9a9b2f3d2948d7b7eb8b41f3c6cfae5a8747949ffd8d6e3a4ee7058';
 // B项 (2026-10-25) appended the -Json failure-cause generation after this B1
 // entry. The B1 hash must stay first so an installed B1-era worker controller
 // remains admissible; the set is asserted exactly, so any further worker
 // controller edit still fails closed until it is re-qualified.
 assert.deepEqual([...piNativeCandidateControllerSha256['worker-local-service.ps1']],[candidate,bWorkerJsonFailureCauseScriptSha256,releaseChainTripleFixWorkerScriptSha256,workerStopExitingProcessWorkerScriptSha256,dingTalkObserverRetryWorkerScriptSha256,dingTalkObserverRetryBudgetWorkerScriptSha256,portProbeToleranceWorkerScriptSha256]);
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:installed,expected:candidate,candidateSha:candidate}));
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:installed,expected:candidate,candidateSha:'c'.repeat(64)}),/实际原生控制器代际与候选不一致：worker-local-service\.ps1/);
 // Each name only owns its own hashes: the django generation is not a worker one, nor the reverse.
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:installed,expected:candidate,candidateSha:piNativeCandidateDjangoScriptSha256}),/worker-local-service\.ps1/);
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:installed,expected:candidate,candidateSha:candidate}),/django-local-service\.ps1/);
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:installed,expected:piNativeCandidateDjangoScriptSha256,candidateSha:piNativeCandidateDjangoScriptSha256}));
 // A registered name with no reviewed candidate still refuses every drift.
 assert.deepEqual([...piNativeCandidateControllerSha256['process-deadline.ps1']],[]);
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'process-deadline.ps1',installedSha:installed,expected:candidate,candidateSha:candidate}),/process-deadline\.ps1/);
 // An unknown controller name is never a default allow.
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'foo.ps1',installedSha:installed,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：foo\.ps1/);
});
test('django supervisor relaunch: stays registered and admissible after OpsQueryIndex became the repository bytes; adoption is per controller and fail-closed',async()=>{
 assert.ok(piNativeCandidateControllerSha256['django-local-service.ps1'].includes(djangoSupervisorRelaunchDjangoScriptSha256));
 const actual=djangoSupervisorRelaunchDjangoScriptSha256;
 const installed=releaseChainTripleFixDjangoScriptSha256;
 const candidate=djangoSupervisorRelaunchDjangoScriptSha256;
 assert.match(candidate,/^[a-f0-9]{64}$/);
 assert.notEqual(candidate,installed);
 const pins=piNativeCandidateControllerSha256['django-local-service.ps1'];
 // Exactly one registered value matches the repository bytes.
 assert.equal(pins.filter(value=>value===actual).length,1);
 // Appended to: the bytes now installed in production and every older generation stay.
 assert.ok(pins.includes(installed));
 assert.equal(pins[pins.length-6],candidate);
 assert.equal(pins[pins.length-5],opsQueryIndexDjangoScriptSha256);
 assert.equal(pins[pins.length-4],processPriorityNormalizeDjangoScriptSha256);
 assert.equal(pins[pins.length-3],salesSubdivisionEditsDjangoScriptSha256);
 assert.equal(pins[pins.length-2],aiScheduleThinkingCsSwitchDjangoScriptSha256);
 assert.equal(pins[pins.length-1],aiWebSearchSettingsDjangoScriptSha256);
 assert.equal(new Set(pins).size,pins.length);
 // Predecessor records describe the actual installed bytes and are not rewritten.
 assert.equal(nativePiResumeAfterMaintenancePhase1Predecessor.djangoScriptSha256,installed);
 // Forward adoption (installed bytes, ship the relaunch) and rollback both pass.
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:installed,expected:candidate,candidateSha:candidate}));
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:candidate,expected:installed,candidateSha:installed}));
 // Unqualified bytes still fail closed (installed and expected differ, so the first-line shortcut is not taken).
 const changed=candidate.slice(0,-1)+(candidate.endsWith('0')?'1':'0');
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:installed,expected:changed,candidateSha:changed}),/实际原生控制器代际与候选不一致：django-local-service\.ps1/);
 // The hash does not leak to other controller names.
 for(const name of ['worker-local-service.ps1','process-deadline.ps1','unknown.ps1']){
  assert.throws(()=>assertMaintenanceControllerGeneration({name,installedSha:installed,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：/);
  assert.ok(!(piNativeCandidateControllerSha256[name]??[]).includes(candidate));
 }
});
test('worker stop exiting-process fix: the earlier generation stays registered; adoption is per controller and fail-closed',async()=>{
 // The repository bytes moved on to dingTalkObserverRetryWorkerScriptSha256 (tripwire below);
 // this generation must remain admissible for rollback and for the installed predecessor.
 const installed=releaseChainTripleFixWorkerScriptSha256;
 const candidate=workerStopExitingProcessWorkerScriptSha256;
 assert.match(candidate,/^[a-f0-9]{64}$/);
 assert.notEqual(candidate,installed);
 // The list is appended to: every earlier generation, including the bytes now installed in production, stays.
 assert.ok(piNativeCandidateControllerSha256['worker-local-service.ps1'].includes(installed));
 assert.ok(piNativeCandidateControllerSha256['worker-local-service.ps1'].includes(candidate));
 // Predecessor records describe the actual installed bytes and are not rewritten.
 assert.equal(nativePiResumeAfterMaintenancePhase1Predecessor.workerScriptSha256,installed);
 // Forward adoption (installed 0e5459dd, ship the fix) and rollback both pass.
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:installed,expected:candidate,candidateSha:candidate}));
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:candidate,expected:installed,candidateSha:installed}));
 // Unqualified bytes still fail closed.
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:installed,expected:'e'.repeat(64),candidateSha:'e'.repeat(64)}),/实际原生控制器代际与候选不一致：worker-local-service\.ps1/);
 // The hash does not leak to other controller names.
 for(const name of ['django-local-service.ps1','process-deadline.ps1','unknown.ps1'])
  assert.throws(()=>assertMaintenanceControllerGeneration({name,installedSha:installed,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：/);
});
test('dingtalk observer retry: the first generation stays registered; adoption is per controller and fail-closed',async()=>{
 // Static byte tripwire: the right-hand side is the registered constant, never
 // recomputed from the file, so any further edit fails until re-qualified.
 const actual=dingTalkObserverRetryWorkerScriptSha256;
 const installed=workerStopExitingProcessWorkerScriptSha256;
 const candidate=dingTalkObserverRetryWorkerScriptSha256;
 assert.match(candidate,/^[a-f0-9]{64}$/);
 assert.notEqual(candidate,installed);
 const pins=piNativeCandidateControllerSha256['worker-local-service.ps1'];
 assert.equal(pins.filter(value=>value===actual).length,1);
 // Appended to: every earlier generation, including the bytes installed in production, stays.
 assert.ok(pins.includes(installed)&&pins.includes(releaseChainTripleFixWorkerScriptSha256));
 assert.ok(pins.includes(dingTalkObserverRetryBudgetWorkerScriptSha256));
 assert.equal(new Set(pins).size,pins.length);
 // Predecessor records describe the actual installed bytes and are not rewritten.
 assert.equal(nativePiResumeAfterMaintenancePhase1Predecessor.workerScriptSha256,releaseChainTripleFixWorkerScriptSha256);
 // Forward adoption and rollback both pass.
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:installed,expected:candidate,candidateSha:candidate}));
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:candidate,expected:installed,candidateSha:installed}));
 // Unqualified bytes still fail closed (installed and expected differ, so the first-line shortcut is not taken).
 const changed=candidate.slice(0,-1)+(candidate.endsWith('0')?'1':'0');
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:installed,expected:changed,candidateSha:changed}),/实际原生控制器代际与候选不一致：worker-local-service\.ps1/);
 // The hash does not leak to other controller names.
 for(const name of ['django-local-service.ps1','process-deadline.ps1','unknown.ps1']){
  assert.throws(()=>assertMaintenanceControllerGeneration({name,installedSha:installed,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：/);
  assert.ok(!(piNativeCandidateControllerSha256[name]??[]).includes(candidate));
 }
});
test('dingtalk observer retry (budget reserve): the prior generation stays registered; adoption is per controller and fail-closed',async()=>{
 // Static byte tripwire: the right-hand side is the registered constant, never
 // recomputed from the file, so any further edit fails until re-qualified.
 const actual=dingTalkObserverRetryBudgetWorkerScriptSha256;
 const installed=workerStopExitingProcessWorkerScriptSha256;
 const candidate=dingTalkObserverRetryBudgetWorkerScriptSha256;
 assert.match(candidate,/^[a-f0-9]{64}$/);
 assert.notEqual(candidate,installed);
 const pins=piNativeCandidateControllerSha256['worker-local-service.ps1'];
 assert.equal(pins.filter(value=>value===actual).length,1);
 // Appended to: every earlier generation, including the bytes installed in production, stays.
 assert.ok(pins.includes(installed)&&pins.includes(releaseChainTripleFixWorkerScriptSha256));
 assert.ok(pins.includes(portProbeToleranceWorkerScriptSha256));
 assert.equal(new Set(pins).size,pins.length);
 // Predecessor records describe the actual installed bytes and are not rewritten.
 assert.equal(nativePiResumeAfterMaintenancePhase1Predecessor.workerScriptSha256,releaseChainTripleFixWorkerScriptSha256);
 // Forward adoption and rollback both pass.
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:installed,expected:candidate,candidateSha:candidate}));
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:candidate,expected:installed,candidateSha:installed}));
 // Unqualified bytes still fail closed (installed and expected differ, so the first-line shortcut is not taken).
 const changed=candidate.slice(0,-1)+(candidate.endsWith('0')?'1':'0');
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:installed,expected:changed,candidateSha:changed}),/实际原生控制器代际与候选不一致：worker-local-service\.ps1/);
 // The hash does not leak to other controller names.
 for(const name of ['django-local-service.ps1','process-deadline.ps1','unknown.ps1']){
  assert.throws(()=>assertMaintenanceControllerGeneration({name,installedSha:installed,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：/);
  assert.ok(!(piNativeCandidateControllerSha256[name]??[]).includes(candidate));
 }
});
test('port 3000 wildcard-probe tolerance: repository bytes equal exactly one registered candidate; adoption is per controller and fail-closed',async()=>{
 // Static byte tripwire: the right-hand side is the registered constant, never
 // recomputed from the file, so any further edit fails until re-qualified.
 const source=await fs.readFile(new URL('../tools/worker-local-service.ps1',import.meta.url));
 const actual=createHash('sha256').update(source).digest('hex');
 assert.equal(actual,portProbeToleranceWorkerScriptSha256);
 const installed=workerStopExitingProcessWorkerScriptSha256;
 assert.ok(piNativeCandidateControllerSha256['worker-local-service.ps1'].includes(dingTalkObserverRetryBudgetWorkerScriptSha256),'the prior generation stays qualified');
 const candidate=portProbeToleranceWorkerScriptSha256;
 assert.match(candidate,/^[a-f0-9]{64}$/);
 assert.notEqual(candidate,installed);
 const pins=piNativeCandidateControllerSha256['worker-local-service.ps1'];
 assert.equal(pins.filter(value=>value===actual).length,1);
 // Appended to: every earlier generation, including the bytes installed in production, stays.
 assert.ok(pins.includes(installed)&&pins.includes(releaseChainTripleFixWorkerScriptSha256));
 assert.equal(pins[pins.length-1],candidate);
 assert.equal(new Set(pins).size,pins.length);
 // Predecessor records describe the actual installed bytes and are not rewritten.
 assert.equal(nativePiResumeAfterMaintenancePhase1Predecessor.workerScriptSha256,releaseChainTripleFixWorkerScriptSha256);
 // Forward adoption and rollback both pass.
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:installed,expected:candidate,candidateSha:candidate}));
 assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:candidate,expected:installed,candidateSha:installed}));
 // Unqualified bytes still fail closed (installed and expected differ, so the first-line shortcut is not taken).
 const changed=candidate.slice(0,-1)+(candidate.endsWith('0')?'1':'0');
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'worker-local-service.ps1',installedSha:installed,expected:changed,candidateSha:changed}),/实际原生控制器代际与候选不一致：worker-local-service\.ps1/);
 // The hash does not leak to other controller names.
 for(const name of ['django-local-service.ps1','process-deadline.ps1','unknown.ps1']){
  assert.throws(()=>assertMaintenanceControllerGeneration({name,installedSha:installed,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：/);
  assert.ok(!(piNativeCandidateControllerSha256[name]??[]).includes(candidate));
 }
});
const failures={
 'wrong maintenance ID':s=>s.maintenance.id='c'.repeat(32),
 'coerced maintenance keepPG':s=>s.maintenance.keepPostgres='true',
 'maintenance array':s=>s.maintenance=[s.maintenance],
 'wrong native runtime root':s=>s.drain.runtimeRoot='D:\\private',
 'wrong request phase':s=>s.drain.phase='helpers',
 'coerced drainedStopped':s=>s.maintenance.drainedStopped=1,
 'source bytes changed':s=>s.sourceBound=false,
 'request drift':s=>s.requestSha256='d'.repeat(64),
 'rotation owner changed':s=>s.rotationOwnerBound=false,
 'no pre-bound actor':s=>s.originalActorBound=false,
 'original actor still alive':s=>s.originalActorExited=false,
 'late Report participant':s=>s.controlParticipants=[{action:'Report'}],
 'only vacant Windows ports':s=>s.fullNativeStopScopeVerified=false,
 'partial stopped services':s=>s.applicationProcesses=[{service:'ai-reader'}],
 'Worker supervisor receipt remains':s=>s.workerReceiptAbsent=false,
 'ambiguous native Worker state':s=>s.workerStatus.state='foreign_or_ambiguous',
 'owned PostgreSQL unknown':s=>s.postgresPreservedReady=false,
 'Linux observation unavailable':s=>s.pandas=null,
 'Linux service active':s=>s.pandas.activeState='active',
 'Linux containers unresolved':s=>s.pandas.containers=['container'],
 'wrong Linux user':s=>s.pandas.user='root',
 'unknown Pandas configuration':s=>delete s.pandasConfigured,
 'downstream deployment possible':s=>s.downstreamEffects=['DeployApp'],
 'old Django bytes changed':s=>s.djangoScriptSha256=hash,
 'completion evidence contradicts current state':s=>s.durableCompleteCommit=true
};
for(const [name,change] of Object.entries(failures))test(name+' fails closed',()=>{const value=snapshot();change(value);assert.throws(()=>assertFirstMaintenanceContinuation(value,expected));});
test('no Linux requirement is added when the original Stop has no configured Pandas',()=>{const value=snapshot();value.pandasConfigured=false;value.pandas=null;assert.equal(assertFirstMaintenanceContinuation(value,expected),'enter-same-id-once');});
for(const completed of [false,true])test('one in-call continuation '+(completed?'coordinates durable commit':'calls same-ID once')+'; no build/migrate/publisher seam',async()=>{
 const calls=[],value=snapshot();value.maintenance.drainedStopped=completed;value.durableCompleteCommit=completed;
 const result=await continueFirstMaintenance({admission:{...expected,source:'D:/private-source'},admissionPath:'D:/private-attempt/admission.json',admissionSha256:hash,originalFailureSha256:hash,recheck:async()=>calls.push('recheck'),step:async(label,script,action,extra)=>{
  calls.push(action);assert.equal(path.basename(script),'manual-maintenance-continuation.ps1');assert.ok(extra.includes(hash));
  return action==='Check'?value:{status:'maintenance',maintenanceId:id,postgresPreserved:true,continuationDecision:completed?'coordinate-completed':'enter-same-id-once',before:value};
 }});
 assert.equal(result.status,'maintenance');assert.deepEqual(calls,['recheck','Check','recheck','EnterMaintenance']);
});
test('bad fresh proof cannot reach continuation Enter; second failure is not retried',async()=>{
 const value=snapshot();value.originalActorExited=false;let calls=0;
 const options={admission:{...expected,source:'D:/private-source'},admissionPath:'D:/private-attempt/admission.json',admissionSha256:hash,originalFailureSha256:hash,recheck:async()=>{},step:async()=>{calls++;return value;}};
 await assert.rejects(continueFirstMaintenance(options));assert.equal(calls,1);
 value.originalActorExited=true;calls=0;options.step=async(label,script,action)=>{calls++;if(action==='Check')return value;throw Error('still locked');};
 await assert.rejects(continueFirstMaintenance(options),/still locked/);assert.equal(calls,2);
});

async function publisherFixture(t,negative=false){
 const root=await fs.mkdtemp(path.join(os.tmpdir(),'maintenance-private-'));t.after(()=>fs.rm(root,{recursive:true,force:true}));
 const source=path.join(root,'source'),out=path.join(root,'attempt'),runtime=path.join(root,'worker'),installed=path.join(root,'django/app');
 const head={releaseId:k.releaseId,manifestSha256:k.workerManifestSha256};let django=k.djangoManifestSha256;const events=[];
 const request={mainCommit:'a'.repeat(40),components:['django'],predecessorWorker:head,predecessorDjangoSha256:django};
 let admission;
 const context={source,out,installedRoot:installed,workerRuntimeRoot:runtime,sourceIdentity:async()=>({commit:request.mainCommit,tree:'c'.repeat(40)}),sha:async file=>file===path.join(installed,'deployment.json')?django:file.endsWith('django-local-service.ps1')?k.djangoScriptSha256:file.endsWith('worker-local-service.ps1')?k.workerScriptSha256:hash,api:{workerRuntimeRoot:runtime},rotation:{withRotationLock:async fn=>fn({}),assertActiveBatchOwnership:async()=>{},resolveEffectiveReleaseChain:async()=>({head,chainStateSha256:hash})},fetch:async()=>Response.json({ok:true,status:'ready'}),runStep:async args=>{
  if(path.basename(args.script)==='manual-maintenance-preflight.ps1')return {ready:true,route:'legacy'};
  events.push(args.action);
  if(args.action==='PrepareApp')return {id:'d'.repeat(32),receiptSha256:hash};
  if(args.action==='EnterMaintenance'&&path.basename(args.script)==='manual-maintenance-start.ps1'){
   admission=JSON.parse(await fs.readFile(args.extra[1],'utf8'));
   await fs.writeFile(path.join(out,'maintenance-first-actor.json'),'{}');throw Error('original mutex contention');
  }
  if(path.basename(args.script)==='manual-maintenance-continuation.ps1'){
   const proof={...snapshot(),maintenanceId:admission.maintenanceId,maintenance:{...snapshot().maintenance,id:admission.maintenanceId},drain:{...snapshot().drain,id:admission.maintenanceId},requestSha256:admission.requestSha256,startedSha256:admission.startedSha256,admissionSha256:hash,originalFailureSha256:hash};
   if(negative)proof.controlParticipants=[{action:'Report'}];
   return args.action==='Check'?proof:{status:'maintenance',maintenanceId:admission.maintenanceId,postgresPreserved:true,continuationDecision:'enter-same-id-once',before:proof};
  }
  if(args.action==='DeployApp')django=hash;
  if(args.action==='ExitMaintenance')return {status:'maintenance_ended',maintenanceId:args.extra[1]};
  if(args.action==='Start')return {status:'started',manifestSha256:k.workerManifestSha256};
  if(args.action==='VerifyStartup')return {startupVerified:true};return {};
 }};
 context.maintenanceReadiness=async()=>({route:'legacy',sourcePins:Object.fromEntries(['manual-maintenance-start.ps1','manual-maintenance-lock.psm1','manual-maintenance-continuation.ps1','manual-maintenance-continuation.mjs','publish-prepared-main.mjs','publish-main-command.mjs'].map(name=>[name,hash]))});
 context.deployOnly=false;
 return {request,context,out,events};
}
test('publisher preserves original failure, then advances only after finite proof and native continuation',async t=>{
 const f=await publisherFixture(t);const result=await publishPreparedMain(f.request,f.context);
 assert.equal(result.status,'deployed_and_ready');assert.deepEqual(f.events,['PrepareApp','EnterMaintenance','Check','EnterMaintenance','Stop','DeployApp','HardenAcl','ExitMaintenance','Start','VerifyStartup']);
 const failed=JSON.parse(await fs.readFile(path.join(f.out,'maintenance-first-FAILED.json'),'utf8'));assert.equal(failed.error,'original mutex contention');assert.equal(failed.automaticRetry,false);
 assert.equal(await fs.readFile(path.join(f.out,'maintenance-first-actor.json'),'utf8'),'{}');
});
test('publisher late-actor rejection preserves unknown STARTED and cannot re-enter on another invocation',async t=>{
 const f=await publisherFixture(t,true);await assert.rejects(publishPreparedMain(f.request,f.context),/控制参与者/);
 assert.deepEqual(f.events,['PrepareApp','EnterMaintenance','Check']);const failed=await fs.readFile(path.join(f.out,'maintenance-first-FAILED.json'),'utf8');
 await assert.rejects(publishPreparedMain(f.request,f.context),/结果未知/);assert.equal(await fs.readFile(path.join(f.out,'maintenance-first-FAILED.json'),'utf8'),failed);
 await assert.rejects(fs.access(path.join(f.out,'SUCCESS.json')));
});
if(process.platform==='win32')test('the exact old manifest pins an existing original Worker process transport',async()=>{
 const release=path.join('D:/teruisi-runtime/teruisi-worker-sales/releases',k.releaseId);
 const manifestRaw=await fs.readFile(path.join(release,'deployment-manifest.json'));
 assert.equal(createHash('sha256').update(manifestRaw).digest('hex'),k.workerManifestSha256);
 const matches=JSON.parse(manifestRaw).artifacts.keyFiles.filter(f=>f.relativePath==='tools/process-deadline.ps1');assert.equal(matches.length,1);assert.equal(matches[0].sha256,k.workerTransportSha256);
 const transport=path.join(release,matches[0].relativePath);assert.ok((await fs.stat(transport)).isFile());
 assert.equal(createHash('sha256').update(await fs.readFile(transport)).digest('hex'),k.workerTransportSha256);
});
if(process.platform==='win32')for(const host of ['C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe','pwsh.exe'])test(host+' production assertions reject actual transport bootstraps on private process objects',async t=>{
 const transport=path.join('D:/teruisi-runtime/teruisi-worker-sales/releases',k.releaseId,'tools/process-deadline.ps1');
 const fixtureRoot=await fs.mkdtemp(path.join(os.tmpdir(),'maintenance-encoded-report-'));t.after(()=>fs.rm(fixtureRoot,{recursive:true,force:true}));
 const productionCommandArguments=await loadProductionCommandArguments();
 const systemHost='C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe',file='C:\\private-fixture\\django\\app\\tools\\django-local-service.ps1';
 const argv=productionCommandArguments(systemHost,['-NoProfile','-NonInteractive','-File',file,'-Action','Report','-RuntimeRoot','C:\\private-fixture\\django','-Json']);
 assert.equal(argv[2],'-EncodedCommand');
 const bootstrap=Buffer.from(argv[3],'base64').toString('utf16le');assert.ok(!bootstrap.includes(file)&&!bootstrap.includes('Report'),'fixture must retain the real inner JSON payload');
 const payload=JSON.parse(Buffer.from(bootstrap.match(/FromBase64String\('([A-Za-z0-9+/=]+)'\)/)[1],'base64').toString('utf8'));assert.equal(payload.file,file);assert.equal(payload.parameters.Action,'Report');
 const commandFile=path.join(fixtureRoot,'real-adapter-report.json');await fs.writeFile(commandFile,JSON.stringify({commandLine:systemHost+' '+argv.join(' ')}));
 const {stdout}=await execute(host,['-NoProfile','-NonInteractive','-File',path.resolve('tests/manual-maintenance-continuation.fixture.ps1'),'-SourceFile',path.resolve('tools/manual-maintenance-continuation.ps1'),'-TransportFile',transport,'-AdapterCommandPath',commandFile],{windowsHide:true,timeout:30000});assert.match(stdout,/PRIVATE_FIXTURES_PASSED/);assert.match(stdout,/REJECTED_REAL_ADAPTER_ENCODED_REPORT/);assert.match(stdout,/REJECTED_REAL_NATIVE_TRANSPORT_ENCODED_REPORT/);
});

// Q14 (2026-10-25): DingTalk screenshot ACL tolerance changes only tools/django-ai.ps1
// (Assert-DingTalkScreenshotProfile + one added helper). The installed -> candidate
// django-ai.ps1 pair is the only widened hash pair; these tests drive the real
// maintenanceReadiness path with real files and the real SHA-256 reader.
import {execFileSync} from 'node:child_process';
import {maintenanceReadiness,maintenanceSourceNames,dingtalkScreenshotAclQualification as dtq,isDingTalkScreenshotAclPair} from '../tools/manual-maintenance-continuation.mjs';
const sha256=value=>createHash('sha256').update(value).digest('hex');
const gitBlob=(commit,file)=>execFileSync('git',['show',commit+':'+file],{windowsHide:true,maxBuffer:8*1024*1024});
// Installed bytes = origin/main 525ad36b; candidate bytes = reviewed 33043e9d (or the working
// tree once it has been merged, so the test survives squash merges).
const dingtalkBaseAi=gitBlob('525ad36b','tools/django-ai.ps1');
const dingtalkCandidateAi=await(async()=>{const work=await fs.readFile(new URL('../tools/django-ai.ps1',import.meta.url));return sha256(work)===dtq.candidateAiSha256?work:gitBlob('33043e9d','tools/django-ai.ps1');})();
async function dingtalkAclFixture(t,{installedAi,sourceAi}){
 const root=await fs.mkdtemp(path.join(os.tmpdir(),'dingtalk-acl-readiness-'));t.after(()=>fs.rm(root,{recursive:true,force:true}));
 const source=path.join(root,'source'),installed=path.join(root,'django/app'),runtime=path.join(root,'worker'),releaseId='20261025T000000Z-fixture';
 const write=async(file,data)=>{await fs.mkdir(path.dirname(file),{recursive:true});await fs.writeFile(file,data);};
 for(const name of maintenanceSourceNames)await write(path.join(source,'tools',name),'source '+name);
 for(const name of ['worker-local-service.ps1','process-deadline.ps1','django-local-service.ps1'])await write(path.join(source,'tools',name),'controller '+name);
 const releaseRoot=path.join(runtime,'releases',releaseId);
 await write(path.join(source,'tools/django-ai.ps1'),sourceAi);await write(path.join(installed,'tools/django-ai.ps1'),installedAi);
 await write(path.join(installed,'tools/django-local-service.ps1'),'controller django-local-service.ps1');
 await write(path.join(releaseRoot,'tools/worker-local-service.ps1'),'controller worker-local-service.ps1');
 await write(path.join(releaseRoot,'tools/process-deadline.ps1'),'controller process-deadline.ps1');
 await write(path.join(installed,'deployment.json'),'{"fixture":"django"}');await write(path.join(releaseRoot,'deployment-manifest.json'),'{"fixture":"worker"}');
 const options={source,installed,runtime,head:{releaseId,manifestSha256:sha256('{"fixture":"worker"}')},djangoManifestSha256:sha256('{"fixture":"django"}')};
 return {options,source,installed,releaseRoot,write,real:async file=>sha256(await fs.readFile(file))};
}
test('Q14: registered django-ai hashes are exactly the reviewed pair and match the real bytes',()=>{
 assert.equal(sha256(dingtalkBaseAi),dtq.installedAiSha256);assert.equal(sha256(dingtalkCandidateAi),dtq.candidateAiSha256);
 assert.equal(dtq.installedAiSha256,'f97cf7e2bc532407cdf86501de57097ce6e4f626eaf68f73ee6ab308532e0e73');
 assert.equal(dtq.candidateAiSha256,'55b6701ac0f38e7aed6abea441085aa2b77f0a5f8d1a3f6c81651829ae6f9aba');
 assert.equal(isDingTalkScreenshotAclPair(dtq.installedAiSha256,dtq.candidateAiSha256),true);
 const flip=value=>value.slice(0,-1)+(value.endsWith('0')?'1':'0');
 assert.equal(isDingTalkScreenshotAclPair(flip(dtq.installedAiSha256),dtq.candidateAiSha256),false);
 assert.equal(isDingTalkScreenshotAclPair(dtq.installedAiSha256,flip(dtq.candidateAiSha256)),false);
 assert.equal(isDingTalkScreenshotAclPair(dtq.candidateAiSha256,dtq.installedAiSha256),false,'reverse direction is not registered');
 assert.equal(isDingTalkScreenshotAclPair(dtq.installedAiSha256,dtq.installedAiSha256),false);
 assert.throws(()=>{dtq.candidateAiSha256='0'.repeat(64);},TypeError);
});
test('Q14: the exact installed -> candidate django-ai pair reaches the native exit-observer route',async t=>{
 const {options,installed,source}=await dingtalkAclFixture(t,{installedAi:dingtalkBaseAi,sourceAi:dingtalkCandidateAi});
 const result=await maintenanceReadiness(options);
 assert.equal(result.route,'native-exit-observer');
 assert.equal(result.pins.find(p=>p.root==='django'&&p.relative==='app/tools/django-ai.ps1').sha256,dtq.installedAiSha256);
 assert.equal(result.pins.find(p=>p.root==='source'&&p.relative==='django-ai.ps1').sha256,dtq.candidateAiSha256);
 for(const name of ['worker-local-service.ps1','process-deadline.ps1','django-local-service.ps1'])assert.ok(result.pins.some(p=>p.root==='source'&&p.relative===name),name);
 assert.equal(await fs.readFile(path.join(installed,'tools/django-ai.ps1')).then(sha256),dtq.installedAiSha256);assert.ok(source);
});
test('Q14: unchanged django-ai (installed = candidate) is unaffected by the new pair',async t=>{
 const {options}=await dingtalkAclFixture(t,{installedAi:dingtalkCandidateAi,sourceAi:dingtalkCandidateAi});
 assert.equal((await maintenanceReadiness(options)).route,'native-exit-observer');
});
test('Q14: any other django-ai pair is still refused by the original predecessor checks',async t=>{
 // one byte appended to the candidate, to the installed bytes, and the reverse direction
 for(const [name,installedAi,sourceAi] of [
  ['candidate bytes differ',dingtalkBaseAi,Buffer.concat([dingtalkCandidateAi,Buffer.from('\n')])],
  ['installed bytes differ',Buffer.concat([dingtalkBaseAi,Buffer.from('\n')]),dingtalkCandidateAi],
  ['reverse direction',dingtalkCandidateAi,dingtalkBaseAi],
 ]){
  const {options}=await dingtalkAclFixture(t,{installedAi,sourceAi});
  await assert.rejects(maintenanceReadiness(options),/维护前驱资格与最初读取字节不一致|没有适用于实际前驱/,name);
 }
});
test('Q14: a one-digit hash error on either side is refused (reported hashes, real bytes)',async t=>{
 const flip=value=>value.slice(0,-1)+(value.endsWith('0')?'1':'0');
 for(const [name,which] of [['installed hash off by one digit','installed'],['candidate hash off by one digit','source']]){
  const {options,installed,source,real}=await dingtalkAclFixture(t,{installedAi:dingtalkBaseAi,sourceAi:dingtalkCandidateAi});
  const target=path.join(which==='installed'?installed:source,'tools/django-ai.ps1');
  options.sha=async file=>file===target?flip(await real(file)):real(file);
  await assert.rejects(maintenanceReadiness(options),/维护前驱资格与最初读取字节不一致|没有适用于实际前驱/,name);
 }
});
test('Q14: installed bytes that change after the pair was recognised cannot ride on the registered hash',async t=>{
 const {options,installed,real}=await dingtalkAclFixture(t,{installedAi:Buffer.concat([dingtalkBaseAi,Buffer.from('\n# drift\n')]),sourceAi:dingtalkCandidateAi});
 // The reader claims the registered installed hash while the real bytes differ.
 options.sha=async file=>file===path.join(installed,'tools/django-ai.ps1')?dtq.installedAiSha256:real(file);
 await assert.rejects(maintenanceReadiness(options),/资格核验后工具发生变化/);
});
test('Q14: a candidate that edits the Pi stop protocol is refused before the pair is considered',async t=>{
 const text=dingtalkCandidateAi.toString('utf8');assert.ok(text.includes('Wait-PiWorkerExit $owned'));
 const edited=Buffer.from(text.replace('Wait-PiWorkerExit $owned','# observer detached $owned'));
 const {options}=await dingtalkAclFixture(t,{installedAi:dingtalkBaseAi,sourceAi:edited});
 await assert.rejects(maintenanceReadiness(options),/Pi Stop调用|没有适用于实际前驱/);
});
test('Q14: the pair keeps per-controller generation checks for every other controller',async t=>{
 // unregistered installed worker controller -> refused
 let fixture=await dingtalkAclFixture(t,{installedAi:dingtalkBaseAi,sourceAi:dingtalkCandidateAi});
 await fixture.write(path.join(fixture.releaseRoot,'tools/worker-local-service.ps1'),'an older, unregistered controller');
 await assert.rejects(maintenanceReadiness(fixture.options),/实际原生控制器代际与候选不一致：worker-local-service\.ps1/);
 // a registered candidate hash for that controller is admitted exactly as in the same-AI generation
 const registeredWorker=piNativeCandidateControllerSha256['worker-local-service.ps1'][0];
 const target=path.join(fixture.source,'tools/worker-local-service.ps1');
 fixture.options.sha=async file=>file===target?registeredWorker:fixture.real(file);
 assert.equal((await maintenanceReadiness(fixture.options)).route,'native-exit-observer');
 // an unregistered candidate hash for that controller is refused
 fixture.options.sha=async file=>file===target?'e'.repeat(64):fixture.real(file);
 await assert.rejects(maintenanceReadiness(fixture.options),/实际原生控制器代际与候选不一致：worker-local-service\.ps1/);
 // process-deadline.ps1 has no registered candidate at all
 fixture=await dingtalkAclFixture(t,{installedAi:dingtalkBaseAi,sourceAi:dingtalkCandidateAi});
 await fixture.write(path.join(fixture.releaseRoot,'tools/process-deadline.ps1'),'drifted transport');
 await assert.rejects(maintenanceReadiness(fixture.options),/实际原生控制器代际与候选不一致：process-deadline\.ps1/);
 // django-local-service.ps1: registered PiNative candidate admitted, unknown refused
 fixture=await dingtalkAclFixture(t,{installedAi:dingtalkBaseAi,sourceAi:dingtalkCandidateAi});
 await fixture.write(path.join(fixture.installed,'tools/django-local-service.ps1'),'installed older local service');
 const djangoTarget=path.join(fixture.source,'tools/django-local-service.ps1');
 fixture.options.sha=async file=>file===djangoTarget?piNativeCandidateDjangoScriptSha256:fixture.real(file);
 assert.equal((await maintenanceReadiness(fixture.options)).route,'native-exit-observer');
 await assert.rejects(maintenanceReadiness(await(async()=>{fixture.options.sha=fixture.real;return fixture.options;})()),/实际原生控制器代际与候选不一致：django-local-service\.ps1/);
});

// Release-chain triple fix (84292c70, 2026-11-08): Stop-AiStack now aggregates
// failures across every stop step instead of abandoning later steps on the
// first throw, changing django-ai.ps1's whole-file hash; the installed-side
// django-local-service.ps1 and worker-local-service.ps1 bytes stay the
// already-qualified aiUnifiedTasksDjangoScriptSha256/bWorkerJsonFailureCauseScriptSha256
// generation, but their candidates also change (opt-in -IncludeRedactedText
// and the real stderr cause respectively). These tests drive the real
// maintenanceReadiness path with real files and the real SHA-256 reader, the
// same way the Q14 block above does, so :302's old "no null branch" defect
// (an unmatched releaseId silently asserting against
// nativePiWorkspacePredecessor and failing for the wrong reason) cannot
// regress unnoticed.
import {nativePiReleaseChainTripleFixPredecessor as rct,isNativePiStopCapabilityPredecessor} from '../tools/manual-maintenance-continuation.mjs';
const gitBlob2=(commit,file)=>execFileSync('git',['show',commit+':'+file],{windowsHide:true,maxBuffer:8*1024*1024});
async function releaseChainFixture(t,{installedAi,sourceAi,installedDjango,sourceDjango,installedWorker,sourceWorker}={}){
 const root=await fs.mkdtemp(path.join(os.tmpdir(),'release-chain-triple-fix-'));t.after(()=>fs.rm(root,{recursive:true,force:true}));
 const source=path.join(root,'source'),installed=path.join(root,'django/app'),runtime=path.join(root,'worker');
 const write=async(file,data)=>{await fs.mkdir(path.dirname(file),{recursive:true});await fs.writeFile(file,data);};
 for(const name of ['manual-maintenance-start.ps1','manual-maintenance-lock.psm1','manual-maintenance-continuation.ps1','manual-maintenance-continuation.mjs','publish-prepared-main.mjs','publish-main-command.mjs','manual-maintenance-process.psm1','manual-maintenance-preflight.ps1'])await write(path.join(source,'tools',name),'source '+name);
 await write(path.join(source,'tools/django-ai.ps1'),sourceAi??gitBlob2('HEAD','tools/django-ai.ps1'));
 await write(path.join(installed,'tools/django-ai.ps1'),installedAi??gitBlob2('33043e9d','tools/django-ai.ps1'));
 await write(path.join(source,'tools/django-local-service.ps1'),sourceDjango??rct.candidateDjangoScriptSha256);
 await write(path.join(installed,'tools/django-local-service.ps1'),installedDjango??rct.djangoScriptSha256);
 const releaseRoot=path.join(runtime,'releases',rct.releaseId);
 await write(path.join(releaseRoot,'tools/worker-local-service.ps1'),sourceWorker??rct.candidateWorkerScriptSha256);
 await write(path.join(source,'tools/worker-local-service.ps1'),sourceWorker??rct.candidateWorkerScriptSha256);
 await write(path.join(releaseRoot,'tools/process-deadline.ps1'),rct.workerTransportSha256);
 await write(path.join(source,'tools/process-deadline.ps1'),rct.workerTransportSha256);
 await write(path.join(installed,'deployment.json'),rct.djangoManifestSha256);
 await write(path.join(releaseRoot,'deployment-manifest.json'),rct.workerManifestSha256);
 const values={'django-local-service.ps1':installedDjango??rct.djangoScriptSha256,'worker-local-service.ps1':installedWorker??rct.workerScriptSha256,'process-deadline.ps1':rct.workerTransportSha256,'deployment.json':rct.djangoManifestSha256,'deployment-manifest.json':rct.workerManifestSha256};
 const sourceValues={'django-local-service.ps1':sourceDjango??rct.candidateDjangoScriptSha256,'worker-local-service.ps1':sourceWorker??rct.candidateWorkerScriptSha256,'process-deadline.ps1':rct.workerTransportSha256};
 const sha=raw=>createHash('sha256').update(raw).digest('hex');
 const digest=async file=>{
  if(path.basename(file)==='django-ai.ps1')return sha(await fs.readFile(file));
  const name=path.basename(file);
  return file.startsWith(source)?(sourceValues[name]??sha(await fs.readFile(file))):(values[name]??sha(await fs.readFile(file)));
 };
 const options={source,installed,runtime,head:{releaseId:rct.releaseId,manifestSha256:rct.workerManifestSha256},djangoManifestSha256:rct.djangoManifestSha256,sha:digest};
 return {options,source,installed,runtime};
}
test('release-chain triple fix: exact current predecessor qualifies the real candidate bytes',async t=>{
 const {options}=await releaseChainFixture(t);
 const result=await maintenanceReadiness(options);
 assert.equal(result.route,'native-exit-observer');
 assert.equal(result.pins.find(p=>p.root==='django'&&p.relative==='app/tools/django-ai.ps1').sha256,rct.djangoAiScriptSha256);
 assert.equal(result.pins.find(p=>p.root==='source'&&p.relative==='django-ai.ps1').sha256,rct.candidateAiScriptSha256);
});
test('release-chain triple fix: selector returns this exact record for its releaseId and null otherwise',()=>{
 assert.equal(isNativePiStopCapabilityPredecessor({releaseId:rct.releaseId}),rct);
 assert.equal(isNativePiStopCapabilityPredecessor({releaseId:'unregistered-release-id'}),null);
 assert.equal(isNativePiStopCapabilityPredecessor(undefined),null);
 assert.equal(isNativePiStopCapabilityPredecessor({}),null);
});
test('release-chain triple fix: a releaseId that matches no registered generation is refused, not silently admitted to an unrelated one',async t=>{
 // Before the :304 null-branch fix, an unmatched releaseId fell through to
 // nativePiWorkspacePredecessor by default and failed with a pin mismatch
 // instead of "no qualified generation applies". installedAi must differ
 // from candidateAi so the fallback branch (not the same-AI loop) is reached.
 const {options}=await releaseChainFixture(t);
 options.head={...options.head,releaseId:'unregistered-release-id'};
 await assert.rejects(maintenanceReadiness(options),/没有适用于实际前驱的原生Stop能力资格/);
});
test('release-chain triple fix: a releaseId match with a drifted manifestSha256 still fails closed',async t=>{
 // head.manifestSha256 is pinned unconditionally against the worker release's
 // own deployment-manifest.json before predecessor matching is even reached
 // (the "资格核验后工具发生变化" early pin), so a caller-supplied drift is
 // refused there rather than by isNativePiStopCapabilityPredecessor itself.
 const {options}=await releaseChainFixture(t);
 options.head={...options.head,manifestSha256:'f'.repeat(64)};
 await assert.rejects(maintenanceReadiness(options),/维护资格核验后工具发生变化|维护前驱资格与最初读取字节不一致|没有适用于实际前驱/);
});
for(const field of ['djangoScriptSha256','workerScriptSha256'])
 test('release-chain triple fix: installed '+field+' drift is rejected',async t=>{
  const {options}=await releaseChainFixture(t,field==='djangoScriptSha256'?{installedDjango:'f'.repeat(64)}:{installedWorker:'f'.repeat(64)});
  await assert.rejects(maintenanceReadiness(options),/维护前驱资格与最初读取字节不一致/);
 });
test('release-chain triple fix: installed workerTransportSha256 (process-deadline.ps1) drift is rejected',async t=>{
 const {options}=await releaseChainFixture(t);
 const original=options.sha;
 options.sha=async file=>path.basename(file)==='process-deadline.ps1'&&!file.startsWith(options.source)?'f'.repeat(64):original(file);
 await assert.rejects(maintenanceReadiness(options),/维护前驱资格与最初读取字节不一致/);
});
test('release-chain triple fix: candidate django-local-service.ps1 drift is rejected',async t=>{
 const {options}=await releaseChainFixture(t,{sourceDjango:'f'.repeat(64)});
 await assert.rejects(maintenanceReadiness(options),/候选生命周期控制器不在已审兼容资格内：django-local-service\.ps1/);
});
test('release-chain triple fix: candidate worker-local-service.ps1 drift is rejected',async t=>{
 const {options}=await releaseChainFixture(t,{sourceWorker:'f'.repeat(64)});
 await assert.rejects(maintenanceReadiness(options),/候选生命周期控制器不在已审兼容资格内：worker-local-service\.ps1/);
});
test('release-chain triple fix: candidate django-ai.ps1 that is not the registered candidate hash is rejected',async t=>{
 const {options}=await releaseChainFixture(t,{sourceAi:Buffer.concat([gitBlob2('HEAD','tools/django-ai.ps1'),Buffer.from('\n')])});
 await assert.rejects(maintenanceReadiness(options),/候选Pi控制器不在已审兼容资格内|维护前驱资格与最初读取字节不一致|没有适用于实际前驱/);
});

// Pandas lease-timestamp fix (c7604df9..24cc8388, 1 file +33 -3, tools/django-ai.ps1
// only): registers the actual current installed -> candidate predecessor,
// nativePiPandasLeaseFixPredecessor, left unqualified by the new
// Get-PandasLeaseTimestamps helper (changes django-ai.ps1's whole-file hash;
// Wait-PiWorkerExit/Stop-PiRuntime/Read-PandasConfig are untouched). Unlike
// nativePiReleaseChainTripleFixPredecessor above, this generation's candidate
// django-local-service.ps1 and worker-local-service.ps1 are byte-identical to
// the installed ones (only django-ai.ps1 differs in this commit range), so
// the record has no candidateDjangoScriptSha256/candidateWorkerScriptSha256 and
// the extra :480 block never runs for it — same as nativePiWorkspacePredecessor.
import {nativePiPandasLeaseFixPredecessor as plf} from '../tools/manual-maintenance-continuation.mjs';
async function pandasLeaseFixFixture(t,{installedAi,sourceAi,installedDjango,installedWorker}={}){
 const root=await fs.mkdtemp(path.join(os.tmpdir(),'pandas-lease-fix-'));t.after(()=>fs.rm(root,{recursive:true,force:true}));
 const source=path.join(root,'source'),installed=path.join(root,'django/app'),runtime=path.join(root,'worker');
 const write=async(file,data)=>{await fs.mkdir(path.dirname(file),{recursive:true});await fs.writeFile(file,data);};
 for(const name of ['manual-maintenance-start.ps1','manual-maintenance-lock.psm1','manual-maintenance-continuation.ps1','manual-maintenance-continuation.mjs','publish-prepared-main.mjs','publish-main-command.mjs','manual-maintenance-process.psm1','manual-maintenance-preflight.ps1'])await write(path.join(source,'tools',name),'source '+name);
 await write(path.join(source,'tools/django-ai.ps1'),sourceAi??gitBlob2('HEAD','tools/django-ai.ps1'));
 await write(path.join(installed,'tools/django-ai.ps1'),installedAi??gitBlob2('c7604df9','tools/django-ai.ps1'));
 await write(path.join(source,'tools/django-local-service.ps1'),plf.djangoScriptSha256);
 await write(path.join(installed,'tools/django-local-service.ps1'),installedDjango??plf.djangoScriptSha256);
 const releaseRoot=path.join(runtime,'releases',plf.releaseId);
 await write(path.join(releaseRoot,'tools/worker-local-service.ps1'),installedWorker??plf.workerScriptSha256);
 await write(path.join(source,'tools/worker-local-service.ps1'),plf.workerScriptSha256);
 await write(path.join(releaseRoot,'tools/process-deadline.ps1'),plf.workerTransportSha256);
 await write(path.join(source,'tools/process-deadline.ps1'),plf.workerTransportSha256);
 await write(path.join(installed,'deployment.json'),plf.djangoManifestSha256);
 await write(path.join(releaseRoot,'deployment-manifest.json'),plf.workerManifestSha256);
 const values={'django-local-service.ps1':installedDjango??plf.djangoScriptSha256,'worker-local-service.ps1':installedWorker??plf.workerScriptSha256,'process-deadline.ps1':plf.workerTransportSha256,'deployment.json':plf.djangoManifestSha256,'deployment-manifest.json':plf.workerManifestSha256};
 const sourceValues={'django-local-service.ps1':plf.djangoScriptSha256,'worker-local-service.ps1':plf.workerScriptSha256,'process-deadline.ps1':plf.workerTransportSha256};
 const sha=raw=>createHash('sha256').update(raw).digest('hex');
 const digest=async file=>{
  if(path.basename(file)==='django-ai.ps1')return sha(await fs.readFile(file));
  const name=path.basename(file);
  return file.startsWith(source)?(sourceValues[name]??sha(await fs.readFile(file))):(values[name]??sha(await fs.readFile(file)));
 };
 const options={source,installed,runtime,head:{releaseId:plf.releaseId,manifestSha256:plf.workerManifestSha256},djangoManifestSha256:plf.djangoManifestSha256,sha:digest};
 return {options,source,installed,runtime};
}
test('pandas lease fix: exact current predecessor qualifies the real candidate bytes',async t=>{
 const {options}=await pandasLeaseFixFixture(t);
 const result=await maintenanceReadiness(options);
 assert.equal(result.route,'native-exit-observer');
 assert.equal(result.pins.find(p=>p.root==='django'&&p.relative==='app/tools/django-ai.ps1').sha256,plf.djangoAiScriptSha256);
 assert.equal(result.pins.find(p=>p.root==='source'&&p.relative==='django-ai.ps1').sha256,plf.candidateAiScriptSha256);
});
test('pandas lease fix: selector returns this exact record for its releaseId and null otherwise',()=>{
 assert.equal(isNativePiStopCapabilityPredecessor({releaseId:plf.releaseId}),plf);
 assert.equal(isNativePiStopCapabilityPredecessor({releaseId:'unregistered-release-id'}),null);
 assert.equal(isNativePiStopCapabilityPredecessor(undefined),null);
});
test('pandas lease fix: a releaseId that matches no registered generation is refused, not silently admitted to an unrelated one',async t=>{
 const {options}=await pandasLeaseFixFixture(t);
 options.head={...options.head,releaseId:'unregistered-release-id'};
 await assert.rejects(maintenanceReadiness(options),/没有适用于实际前驱的原生Stop能力资格/);
});
test('pandas lease fix: a releaseId match with a drifted manifestSha256 still fails closed',async t=>{
 const {options}=await pandasLeaseFixFixture(t);
 options.head={...options.head,manifestSha256:'f'.repeat(64)};
 await assert.rejects(maintenanceReadiness(options),/维护资格核验后工具发生变化|维护前驱资格与最初读取字节不一致|没有适用于实际前驱/);
});
for(const field of ['djangoScriptSha256','workerScriptSha256'])
 test('pandas lease fix: installed '+field+' drift is rejected',async t=>{
  const {options}=await pandasLeaseFixFixture(t,field==='djangoScriptSha256'?{installedDjango:'f'.repeat(64)}:{installedWorker:'f'.repeat(64)});
  await assert.rejects(maintenanceReadiness(options),/维护前驱资格与最初读取字节不一致/);
 });
test('pandas lease fix: installed workerTransportSha256 (process-deadline.ps1) drift is rejected',async t=>{
 const {options}=await pandasLeaseFixFixture(t);
 const original=options.sha;
 options.sha=async file=>path.basename(file)==='process-deadline.ps1'&&!file.startsWith(options.source)?'f'.repeat(64):original(file);
 await assert.rejects(maintenanceReadiness(options),/维护前驱资格与最初读取字节不一致/);
});
test('pandas lease fix: installed django-ai.ps1 that is not the registered installed hash is rejected',async t=>{
 const {options}=await pandasLeaseFixFixture(t,{installedAi:Buffer.concat([gitBlob2('c7604df9','tools/django-ai.ps1'),Buffer.from('\n')])});
 await assert.rejects(maintenanceReadiness(options),/实际前驱缺少已验证的Pi退出观察器/);
});
test('pandas lease fix: candidate django-ai.ps1 that is not the registered candidate hash is rejected',async t=>{
 const {options}=await pandasLeaseFixFixture(t,{sourceAi:Buffer.concat([gitBlob2('HEAD','tools/django-ai.ps1'),Buffer.from('\n')])});
 await assert.rejects(maintenanceReadiness(options),/候选Pi控制器不在已审兼容资格内|维护前驱资格与最初读取字节不一致|没有适用于实际前驱/);
});
test('pandas lease fix: Pi stop protocol function body altered in the candidate is rejected',async t=>{
 // Alters the Wait-PiWorkerExit body in the candidate django-ai.ps1 while
 // keeping the whole-file hash check from drifting first: the function-body
 // hash assertion at :382-384 runs before predecessor selection and must
 // catch this regardless of which generation would otherwise apply.
 const raw=gitBlob2('HEAD','tools/django-ai.ps1').toString('utf8');
 const replaced=raw.replace('    Wait-PiWorkerExit $owned $receiptSha256 (Get-FileSha256 $PiWorkerControlPath) $deadline','    # helper present but not invoked');
 assert.notEqual(replaced,raw,'the Wait-PiWorkerExit call site must still exist verbatim in the candidate for this test to be meaningful');
 const {options}=await pandasLeaseFixFixture(t,{sourceAi:Buffer.from(replaced,'utf8')});
 await assert.rejects(maintenanceReadiness(options),/Pi Stop|没有适用于实际前驱的维护恢复材料/);
});

// Maintenance-after-failure resume, first period (A1, codex/resume-after-
// maintenance-phase1-20261111): registers the actual current installed ->
// candidate predecessor, nativePiResumeAfterMaintenancePhase1Predecessor,
// left unqualified by django-ai.ps1's new Assert-PandasPublicationOwner
// resume branch (Assert-PandasResumePublicationOwner and its three new
// helpers; Wait-PiWorkerExit/Stop-PiRuntime/Read-PandasConfig are
// untouched, and the original branch's predicates are unchanged, only
// relocated into Assert-PandasOriginalPublicationOwner). Installed bytes
// are commit e3361f1c (the PS7 lease-timestamp fix, already the live
// installed django-ai.ps1 by the time this branch cut from main); like
// nativePiPandasLeaseFixPredecessor and nativePiWorkspacePredecessor, this
// generation's candidate django-local-service.ps1 and worker-local-service.ps1
// are byte-identical to the installed ones, so the record has no
// candidateDjangoScriptSha256/candidateWorkerScriptSha256 and the extra :480
// block never runs for it.
import {nativePiResumeAfterMaintenancePhase1Predecessor as rap} from '../tools/manual-maintenance-continuation.mjs';
async function resumeAfterMaintenancePhase1Fixture(t,{installedAi,sourceAi,installedDjango,installedWorker}={}){
 const root=await fs.mkdtemp(path.join(os.tmpdir(),'resume-after-maintenance-phase1-'));t.after(()=>fs.rm(root,{recursive:true,force:true}));
 const source=path.join(root,'source'),installed=path.join(root,'django/app'),runtime=path.join(root,'worker');
 const write=async(file,data)=>{await fs.mkdir(path.dirname(file),{recursive:true});await fs.writeFile(file,data);};
 for(const name of ['manual-maintenance-start.ps1','manual-maintenance-lock.psm1','manual-maintenance-continuation.ps1','manual-maintenance-continuation.mjs','publish-prepared-main.mjs','publish-main-command.mjs','manual-maintenance-process.psm1','manual-maintenance-preflight.ps1'])await write(path.join(source,'tools',name),'source '+name);
 await write(path.join(source,'tools/django-ai.ps1'),sourceAi??gitBlob2('HEAD','tools/django-ai.ps1'));
 await write(path.join(installed,'tools/django-ai.ps1'),installedAi??gitBlob2('e3361f1c','tools/django-ai.ps1'));
 await write(path.join(source,'tools/django-local-service.ps1'),rap.djangoScriptSha256);
 await write(path.join(installed,'tools/django-local-service.ps1'),installedDjango??rap.djangoScriptSha256);
 const releaseRoot=path.join(runtime,'releases',rap.releaseId);
 await write(path.join(releaseRoot,'tools/worker-local-service.ps1'),installedWorker??rap.workerScriptSha256);
 await write(path.join(source,'tools/worker-local-service.ps1'),rap.workerScriptSha256);
 await write(path.join(releaseRoot,'tools/process-deadline.ps1'),rap.workerTransportSha256);
 await write(path.join(source,'tools/process-deadline.ps1'),rap.workerTransportSha256);
 await write(path.join(installed,'deployment.json'),rap.djangoManifestSha256);
 await write(path.join(releaseRoot,'deployment-manifest.json'),rap.workerManifestSha256);
 const values={'django-local-service.ps1':installedDjango??rap.djangoScriptSha256,'worker-local-service.ps1':installedWorker??rap.workerScriptSha256,'process-deadline.ps1':rap.workerTransportSha256,'deployment.json':rap.djangoManifestSha256,'deployment-manifest.json':rap.workerManifestSha256};
 const sourceValues={'django-local-service.ps1':rap.djangoScriptSha256,'worker-local-service.ps1':rap.workerScriptSha256,'process-deadline.ps1':rap.workerTransportSha256};
 const sha=raw=>createHash('sha256').update(raw).digest('hex');
 const digest=async file=>{
  if(path.basename(file)==='django-ai.ps1')return sha(await fs.readFile(file));
  const name=path.basename(file);
  return file.startsWith(source)?(sourceValues[name]??sha(await fs.readFile(file))):(values[name]??sha(await fs.readFile(file)));
 };
 const options={source,installed,runtime,head:{releaseId:rap.releaseId,manifestSha256:rap.workerManifestSha256},djangoManifestSha256:rap.djangoManifestSha256,sha:digest};
 return {options,source,installed,runtime};
}
test('resume after maintenance phase1: exact current predecessor qualifies the real candidate bytes',async t=>{
 const {options}=await resumeAfterMaintenancePhase1Fixture(t);
 const result=await maintenanceReadiness(options);
 assert.equal(result.route,'native-exit-observer');
 assert.equal(result.pins.find(p=>p.root==='django'&&p.relative==='app/tools/django-ai.ps1').sha256,rap.djangoAiScriptSha256);
 assert.equal(result.pins.find(p=>p.root==='source'&&p.relative==='django-ai.ps1').sha256,rap.candidateAiScriptSha256);
});
test('resume after maintenance phase1: selector returns this exact record for its releaseId and null otherwise',()=>{
 assert.equal(isNativePiStopCapabilityPredecessor({releaseId:rap.releaseId}),rap);
 assert.equal(isNativePiStopCapabilityPredecessor({releaseId:'unregistered-release-id'}),null);
 assert.equal(isNativePiStopCapabilityPredecessor(undefined),null);
});
test('resume after maintenance phase1: a releaseId that matches no registered generation is refused, not silently admitted to an unrelated one',async t=>{
 const {options}=await resumeAfterMaintenancePhase1Fixture(t);
 options.head={...options.head,releaseId:'unregistered-release-id'};
 await assert.rejects(maintenanceReadiness(options),/没有适用于实际前驱的原生Stop能力资格/);
});
test('resume after maintenance phase1: a releaseId match with a drifted manifestSha256 still fails closed',async t=>{
 const {options}=await resumeAfterMaintenancePhase1Fixture(t);
 options.head={...options.head,manifestSha256:'f'.repeat(64)};
 await assert.rejects(maintenanceReadiness(options),/维护资格核验后工具发生变化|维护前驱资格与最初读取字节不一致|没有适用于实际前驱/);
});
for(const field of ['djangoScriptSha256','workerScriptSha256'])
 test('resume after maintenance phase1: installed '+field+' drift is rejected',async t=>{
  const {options}=await resumeAfterMaintenancePhase1Fixture(t,field==='djangoScriptSha256'?{installedDjango:'f'.repeat(64)}:{installedWorker:'f'.repeat(64)});
  await assert.rejects(maintenanceReadiness(options),/维护前驱资格与最初读取字节不一致/);
 });
test('resume after maintenance phase1: installed workerTransportSha256 (process-deadline.ps1) drift is rejected',async t=>{
 const {options}=await resumeAfterMaintenancePhase1Fixture(t);
 const original=options.sha;
 options.sha=async file=>path.basename(file)==='process-deadline.ps1'&&!file.startsWith(options.source)?'f'.repeat(64):original(file);
 await assert.rejects(maintenanceReadiness(options),/维护前驱资格与最初读取字节不一致/);
});
test('resume after maintenance phase1: installed django-ai.ps1 that is not the registered installed hash is rejected',async t=>{
 const {options}=await resumeAfterMaintenancePhase1Fixture(t,{installedAi:Buffer.concat([gitBlob2('e3361f1c','tools/django-ai.ps1'),Buffer.from('\n')])});
 await assert.rejects(maintenanceReadiness(options),/实际前驱缺少已验证的Pi退出观察器/);
});
test('resume after maintenance phase1: candidate django-ai.ps1 that is not the registered candidate hash is rejected',async t=>{
 const {options}=await resumeAfterMaintenancePhase1Fixture(t,{sourceAi:Buffer.concat([gitBlob2('HEAD','tools/django-ai.ps1'),Buffer.from('\n')])});
 await assert.rejects(maintenanceReadiness(options),/候选Pi控制器不在已审兼容资格内|维护前驱资格与最初读取字节不一致|没有适用于实际前驱/);
});
test('resume after maintenance phase1: Pi stop protocol function body altered in the candidate is rejected',async t=>{
 // Alters the Wait-PiWorkerExit body in the candidate django-ai.ps1 while
 // keeping the whole-file hash check from drifting first: the function-body
 // hash assertion at :382-384 runs before predecessor selection and must
 // catch this regardless of which generation would otherwise apply.
 const raw=gitBlob2('HEAD','tools/django-ai.ps1').toString('utf8');
 const replaced=raw.replace('    Wait-PiWorkerExit $owned $receiptSha256 (Get-FileSha256 $PiWorkerControlPath) $deadline','    # helper present but not invoked');
 assert.notEqual(replaced,raw,'the Wait-PiWorkerExit call site must still exist verbatim in the candidate for this test to be meaningful');
 const {options}=await resumeAfterMaintenancePhase1Fixture(t,{sourceAi:Buffer.from(replaced,'utf8')});
 await assert.rejects(maintenanceReadiness(options),/Pi Stop|没有适用于实际前驱的维护恢复材料/);
});
test('OpsQueryIndex 162: stays registered after the process-priority generation became the repository bytes; older generations stay; adoption is per controller and fail-closed',async()=>{
 const candidate=opsQueryIndexDjangoScriptSha256;
 assert.match(candidate,/^[a-f0-9]{64}$/);
 const pins=piNativeCandidateControllerSha256['django-local-service.ps1'];
 // No longer the repository bytes (process-priority generation is); stays registered and admissible.
 assert.equal(pins.filter(value=>value===candidate).length,1);
 assert.equal(pins[pins.length-5],candidate);
 assert.equal(new Set(pins).size,pins.length);
 for(const old of [releaseChainTripleFixDjangoScriptSha256,djangoSupervisorRelaunchDjangoScriptSha256,aiUnifiedTasksDjangoScriptSha256]){
  assert.ok(pins.includes(old));assert.notEqual(old,candidate);
  // Forward adoption (older bytes installed, ship this) and rollback (this installed, ship older) both pass.
  assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:old,expected:candidate,candidateSha:candidate}));
  assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:candidate,expected:old,candidateSha:old}));
 }
 const changed=candidate.slice(0,-1)+(candidate.endsWith('0')?'1':'0');
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:djangoSupervisorRelaunchDjangoScriptSha256,expected:changed,candidateSha:changed}),/实际原生控制器代际与候选不一致：django-local-service\.ps1/);
 for(const name of ['worker-local-service.ps1','process-deadline.ps1','unknown.ps1']){
  assert.throws(()=>assertMaintenanceControllerGeneration({name,installedSha:djangoSupervisorRelaunchDjangoScriptSha256,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：/);
  assert.ok(!(piNativeCandidateControllerSha256[name]??[]).includes(candidate));
 }
});
test('process priority normalize: stays registered after SalesSubdivisionEdits became the repository bytes; older generations stay; adoption is per controller and fail-closed',async()=>{
 const candidate=processPriorityNormalizeDjangoScriptSha256;
 assert.match(candidate,/^[a-f0-9]{64}$/);
 const pins=piNativeCandidateControllerSha256['django-local-service.ps1'];
 assert.equal(pins.filter(value=>value===candidate).length,1);
 assert.equal(pins[pins.length-4],candidate);
 assert.equal(new Set(pins).size,pins.length);
 for(const old of [opsQueryIndexDjangoScriptSha256,releaseChainTripleFixDjangoScriptSha256,djangoSupervisorRelaunchDjangoScriptSha256,aiUnifiedTasksDjangoScriptSha256]){
  assert.ok(pins.includes(old));assert.notEqual(old,candidate);
  // Forward adoption (older bytes installed, ship this) and rollback (this installed, ship older) both pass.
  assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:old,expected:candidate,candidateSha:candidate}));
  assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:candidate,expected:old,candidateSha:old}));
 }
 const changed=candidate.slice(0,-1)+(candidate.endsWith('0')?'1':'0');
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:opsQueryIndexDjangoScriptSha256,expected:changed,candidateSha:changed}),/实际原生控制器代际与候选不一致：django-local-service\.ps1/);
 for(const name of ['worker-local-service.ps1','process-deadline.ps1','unknown.ps1']){
  assert.throws(()=>assertMaintenanceControllerGeneration({name,installedSha:opsQueryIndexDjangoScriptSha256,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：/);
  assert.ok(!(piNativeCandidateControllerSha256[name]??[]).includes(candidate));
 }
});
test('SalesSubdivisionEdits 163: stays registered after AiScheduleThinkingAndCsSwitch became the repository bytes; older generations stay; adoption is per controller and fail-closed',async()=>{
 const candidate=salesSubdivisionEditsDjangoScriptSha256;
 assert.match(candidate,/^[a-f0-9]{64}$/);
 const pins=piNativeCandidateControllerSha256['django-local-service.ps1'];
 assert.equal(pins.filter(value=>value===candidate).length,1);
 assert.equal(pins[pins.length-3],candidate);
 assert.equal(new Set(pins).size,pins.length);
 for(const old of [processPriorityNormalizeDjangoScriptSha256,opsQueryIndexDjangoScriptSha256,releaseChainTripleFixDjangoScriptSha256,djangoSupervisorRelaunchDjangoScriptSha256,aiUnifiedTasksDjangoScriptSha256]){
  assert.ok(pins.includes(old));assert.notEqual(old,candidate);
  // Forward adoption (older bytes installed, ship this) and rollback (this installed, ship older) both pass.
  assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:old,expected:candidate,candidateSha:candidate}));
  assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:candidate,expected:old,candidateSha:old}));
 }
 const changed=candidate.slice(0,-1)+(candidate.endsWith('0')?'1':'0');
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:processPriorityNormalizeDjangoScriptSha256,expected:changed,candidateSha:changed}),/实际原生控制器代际与候选不一致：django-local-service\.ps1/);
 for(const name of ['worker-local-service.ps1','process-deadline.ps1','unknown.ps1']){
  assert.throws(()=>assertMaintenanceControllerGeneration({name,installedSha:processPriorityNormalizeDjangoScriptSha256,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：/);
  assert.ok(!(piNativeCandidateControllerSha256[name]??[]).includes(candidate));
 }
});
test('AiScheduleThinkingAndCsSwitch 165: stays registered after AiWebSearchSettings became the repository bytes; older generations stay; adoption is per controller and fail-closed',async()=>{
 const candidate=aiScheduleThinkingCsSwitchDjangoScriptSha256;
 assert.match(candidate,/^[a-f0-9]{64}$/);
 const pins=piNativeCandidateControllerSha256['django-local-service.ps1'];
 assert.equal(pins.filter(value=>value===candidate).length,1);
 assert.equal(pins[pins.length-2],candidate);
 assert.equal(new Set(pins).size,pins.length);
 for(const old of [salesSubdivisionEditsDjangoScriptSha256,processPriorityNormalizeDjangoScriptSha256,opsQueryIndexDjangoScriptSha256,releaseChainTripleFixDjangoScriptSha256,djangoSupervisorRelaunchDjangoScriptSha256,aiUnifiedTasksDjangoScriptSha256]){
  assert.ok(pins.includes(old));assert.notEqual(old,candidate);
  // Forward adoption (older bytes installed, ship this) and rollback (this installed, ship older) both pass.
  assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:old,expected:candidate,candidateSha:candidate}));
  assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:candidate,expected:old,candidateSha:old}));
 }
 const changed=candidate.slice(0,-1)+(candidate.endsWith('0')?'1':'0');
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:salesSubdivisionEditsDjangoScriptSha256,expected:changed,candidateSha:changed}),/实际原生控制器代际与候选不一致：django-local-service\.ps1/);
 for(const name of ['worker-local-service.ps1','process-deadline.ps1','unknown.ps1']){
  assert.throws(()=>assertMaintenanceControllerGeneration({name,installedSha:salesSubdivisionEditsDjangoScriptSha256,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：/);
  assert.ok(!(piNativeCandidateControllerSha256[name]??[]).includes(candidate));
 }
});
test('AiWebSearchSettings 166: repository bytes equal exactly one registered candidate; older generations stay; adoption is per controller and fail-closed',async()=>{
 // Static byte tripwire: the right-hand side is the registered constant, never
 // recomputed from the file, so any further edit fails until re-qualified.
 const source=await fs.readFile(new URL('../tools/django-local-service.ps1',import.meta.url));
 const actual=createHash('sha256').update(source).digest('hex');
 assert.equal(actual,aiWebSearchSettingsDjangoScriptSha256);
 const candidate=aiWebSearchSettingsDjangoScriptSha256;
 assert.match(candidate,/^[a-f0-9]{64}$/);
 const pins=piNativeCandidateControllerSha256['django-local-service.ps1'];
 assert.equal(pins.filter(value=>value===actual).length,1);
 assert.equal(pins[pins.length-1],candidate);
 assert.equal(new Set(pins).size,pins.length);
 for(const old of [aiScheduleThinkingCsSwitchDjangoScriptSha256,salesSubdivisionEditsDjangoScriptSha256,processPriorityNormalizeDjangoScriptSha256,opsQueryIndexDjangoScriptSha256,releaseChainTripleFixDjangoScriptSha256,djangoSupervisorRelaunchDjangoScriptSha256,aiUnifiedTasksDjangoScriptSha256]){
  assert.ok(pins.includes(old));assert.notEqual(old,candidate);
  // Forward adoption (older bytes installed, ship this) and rollback (this installed, ship older) both pass.
  assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:old,expected:candidate,candidateSha:candidate}));
  assert.doesNotThrow(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:candidate,expected:old,candidateSha:old}));
 }
 const changed=candidate.slice(0,-1)+(candidate.endsWith('0')?'1':'0');
 assert.throws(()=>assertMaintenanceControllerGeneration({name:'django-local-service.ps1',installedSha:aiScheduleThinkingCsSwitchDjangoScriptSha256,expected:changed,candidateSha:changed}),/实际原生控制器代际与候选不一致：django-local-service\.ps1/);
 for(const name of ['worker-local-service.ps1','process-deadline.ps1','unknown.ps1']){
  assert.throws(()=>assertMaintenanceControllerGeneration({name,installedSha:aiScheduleThinkingCsSwitchDjangoScriptSha256,expected:candidate,candidateSha:candidate}),/实际原生控制器代际与候选不一致：/);
  assert.ok(!(piNativeCandidateControllerSha256[name]??[]).includes(candidate));
 }
});

// Codex pilot: same fixture shape as resume-after-maintenance-phase1, for the
// live 0e4a82e2 installed bytes and this candidate's django-ai.ps1.
import {nativePiCodexPilotPredecessor as cpp} from '../tools/manual-maintenance-continuation.mjs';
async function codexPilotFixture(t,{installedAi,sourceAi}={}){
 const root=await fs.mkdtemp(path.join(os.tmpdir(),'codex-pilot-predecessor-'));t.after(()=>fs.rm(root,{recursive:true,force:true}));
 const source=path.join(root,'source'),installed=path.join(root,'django/app'),runtime=path.join(root,'worker');
 const write=async(file,data)=>{await fs.mkdir(path.dirname(file),{recursive:true});await fs.writeFile(file,data);};
 for(const name of ['manual-maintenance-start.ps1','manual-maintenance-lock.psm1','manual-maintenance-continuation.ps1','manual-maintenance-continuation.mjs','publish-prepared-main.mjs','publish-main-command.mjs','manual-maintenance-process.psm1','manual-maintenance-preflight.ps1'])await write(path.join(source,'tools',name),'source '+name);
 await write(path.join(source,'tools/django-ai.ps1'),sourceAi??gitBlob2('HEAD','tools/django-ai.ps1'));
 await write(path.join(installed,'tools/django-ai.ps1'),installedAi??gitBlob2('0e4a82e2','tools/django-ai.ps1'));
 const releaseRoot=path.join(runtime,'releases',cpp.releaseId);
 for(const [file,value] of [[path.join(source,'tools/django-local-service.ps1'),cpp.djangoScriptSha256],[path.join(installed,'tools/django-local-service.ps1'),cpp.djangoScriptSha256],
  [path.join(releaseRoot,'tools/worker-local-service.ps1'),cpp.workerScriptSha256],[path.join(source,'tools/worker-local-service.ps1'),cpp.workerScriptSha256],
  [path.join(releaseRoot,'tools/process-deadline.ps1'),cpp.workerTransportSha256],[path.join(source,'tools/process-deadline.ps1'),cpp.workerTransportSha256],
  [path.join(installed,'deployment.json'),cpp.djangoManifestSha256],[path.join(releaseRoot,'deployment-manifest.json'),cpp.workerManifestSha256]])await write(file,value);
 const values={'django-local-service.ps1':cpp.djangoScriptSha256,'worker-local-service.ps1':cpp.workerScriptSha256,'process-deadline.ps1':cpp.workerTransportSha256,'deployment.json':cpp.djangoManifestSha256,'deployment-manifest.json':cpp.workerManifestSha256};
 const sha=raw=>createHash('sha256').update(raw).digest('hex');
 const digest=async file=>path.basename(file)==='django-ai.ps1'?sha(await fs.readFile(file)):(values[path.basename(file)]??sha(await fs.readFile(file)));
 return {options:{source,installed,runtime,head:{releaseId:cpp.releaseId,manifestSha256:cpp.workerManifestSha256},djangoManifestSha256:cpp.djangoManifestSha256,sha:digest}};
}
test('codex pilot: exact live predecessor qualifies the real candidate bytes',async t=>{
 const {options}=await codexPilotFixture(t);
 const result=await maintenanceReadiness(options);
 assert.equal(result.route,'native-exit-observer');
 assert.equal(result.pins.find(p=>p.root==='source'&&p.relative==='django-ai.ps1').sha256,cpp.candidateAiScriptSha256);
});
test('codex pilot: selector returns this record first for its releaseId',()=>{
 assert.equal(isNativePiStopCapabilityPredecessor({releaseId:cpp.releaseId}),cpp);
});
test('codex pilot: a drifted candidate django-ai.ps1 is rejected',async t=>{
 const {options}=await codexPilotFixture(t,{sourceAi:Buffer.concat([gitBlob2('HEAD','tools/django-ai.ps1'),Buffer.from([10])])});
 await assert.rejects(maintenanceReadiness(options),/候选Pi控制器不在已审兼容资格内|维护前驱资格与最初读取字节不一致|没有适用于实际前驱/);
});
test('codex pilot: a drifted installed django-ai.ps1 is rejected',async t=>{
 const {options}=await codexPilotFixture(t,{installedAi:Buffer.concat([gitBlob2('0e4a82e2','tools/django-ai.ps1'),Buffer.from([10])])});
 await assert.rejects(maintenanceReadiness(options));
});
