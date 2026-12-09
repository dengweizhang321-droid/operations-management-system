/** Finite, reviewed structure additions for the manual main publisher. */
import fs from 'node:fs/promises';
import path from 'node:path';
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
const execute=promisify(execFile),sha=bytes=>createHash('sha256').update(bytes).digest('hex');
export const monitoringSchema={version:'teruisi-main-schema-release-v1',additionKind:'JdProductMonitoring',fromGeneration:147,toGeneration:148,steps:['inventory.0016_jd_product_monitoring']};
export const monitoringMigration='backend/inventory/migrations/0016_jd_product_monitoring.py';
export const monitoringRecipe='config/main-schema-releases/inventory-0016.json';
const hex=/^[a-f0-9]{64}$/;
export const tmallSchema={version:'teruisi-main-schema-release-v1',additionKind:'TmallWarehouse',fromGeneration:147,toGeneration:149,steps:['inventory.0016_jd_product_monitoring','inventory.0017_tmall_warehouse']};
export const tmall148Schema={...tmallSchema,fromGeneration:148,steps:['inventory.0017_tmall_warehouse']};
export const tmallMigration='backend/inventory/migrations/0017_tmall_warehouse.py';
export const piAgentSchema={version:'teruisi-main-schema-release-v1',additionKind:'PiAgent',fromGeneration:149,toGeneration:150,steps:['ai_assistant.0084_pi_agent_independent_runtime']};
export const piAgentMigration='backend/ai_assistant/migrations/0084_pi_agent_independent_runtime.py';
export const piWorkspaceSchema={version:'teruisi-main-schema-release-v1',additionKind:'PiWorkspace',fromGeneration:150,toGeneration:151,steps:['ai_assistant.0085_pi_workspace_controls']};
export const piWorkspaceMigration='backend/ai_assistant/migrations/0085_pi_workspace_controls.py';
export const piBusinessSchema={version:'teruisi-main-schema-release-v1',additionKind:'PiBusiness',fromGeneration:151,toGeneration:152,steps:['ai_assistant.0086_pi_business_actions']};
export const piBusinessMigration='backend/ai_assistant/migrations/0086_pi_business_actions.py';
export const piNativeSchema={version:'teruisi-main-schema-release-v1',additionKind:'PiNative',fromGeneration:152,toGeneration:153,steps:['ai_assistant.0087_pi_native_capabilities']};
export const piNativeMigration='backend/ai_assistant/migrations/0087_pi_native_capabilities.py';
export const salesPreflightSchema={version:'teruisi-main-schema-release-v1',additionKind:'SalesPreflightIndex',fromGeneration:153,toGeneration:154,steps:['sales.0012_excluded_business_date_index']};
export const salesPreflightMigration='backend/sales/migrations/0012_excluded_business_date_index.py';
// 154 -> 156: two steps in one generation. workflow.0010 is a RunPython that
// seeds its registry rows into the table workflow.0009 creates, so there is no
// separately installable 155.
export const workflowAutomationSchema={version:'teruisi-main-schema-release-v1',additionKind:'WorkflowAutomation',fromGeneration:154,toGeneration:156,steps:['workflow.0009_automation_projection_b1','workflow.0010_customer_service_chain_modules']};
export const workflowAutomationMigrations=['backend/workflow/migrations/0009_automation_projection_b1.py','backend/workflow/migrations/0010_customer_service_chain_modules.py'];
export const aiTaskFeedbackCandidatesSchema={version:'teruisi-main-schema-release-v1',additionKind:'AiTaskFeedbackCandidates',fromGeneration:156,toGeneration:158,steps:['ai_assistant.0088_task_feedback','ai_assistant.0089_skill_candidates']};
export const aiTaskFeedbackCandidatesMigrations=['backend/ai_assistant/migrations/0088_task_feedback.py','backend/ai_assistant/migrations/0089_skill_candidates.py'];
export const aiUnifiedTasksSchema={version:'teruisi-main-schema-release-v1',additionKind:'AiUnifiedTasks',fromGeneration:158,toGeneration:159,steps:['ai_assistant.0090_unified_tasks']};
// 159 -> 162: three independent single-index migrations in three apps, one generation.
export const opsQueryIndexSchema={version:'teruisi-main-schema-release-v1',additionKind:'OpsQueryIndex',fromGeneration:159,toGeneration:162,steps:['sales.0013_customer_service_online_spec_index','netshop.0005_market_projection_page_index','customer_service.0003_ai_analyzed_at_index']};
export const opsQueryIndexMigrations=['backend/sales/migrations/0013_customer_service_online_spec_index.py','backend/netshop/migrations/0005_market_projection_page_index.py','backend/customer_service/migrations/0003_ai_analyzed_at_index.py'];
// 162 -> 163: one sales migration creating two empty subdivision edit tables; ACL is provisioned by the ordinary Django start.
export const salesSubdivisionEditsSchema={version:'teruisi-main-schema-release-v1',additionKind:'SalesSubdivisionEdits',fromGeneration:162,toGeneration:163,steps:['sales.0014_product_subdivision_edits']};
export const salesSubdivisionEditsMigrations=['backend/sales/migrations/0014_product_subdivision_edits.py'];
// 163 -> 165: two ai_assistant migrations in one generation. 0091 adds a column and a CHECK constraint
// on the existing ai_dingtalk_schedules table (no new table); 0092 creates the one-row
// ai_customer_service_auto_analysis_settings singleton. ACL for the new table is provisioned by the
// ordinary Django start (database_contract.provision), like SalesSubdivisionEdits.
export const aiScheduleThinkingAndCsSwitchSchema={version:'teruisi-main-schema-release-v1',additionKind:'AiScheduleThinkingAndCsSwitch',fromGeneration:163,toGeneration:165,steps:['ai_assistant.0091_schedule_thinking_level','ai_assistant.0092_customer_service_auto_analysis_settings']};
export const aiScheduleThinkingAndCsSwitchMigrations=['backend/ai_assistant/migrations/0091_schedule_thinking_level.py','backend/ai_assistant/migrations/0092_customer_service_auto_analysis_settings.py'];
// 165 -> 166: one ai_assistant migration creating the one-row ai_web_search_settings singleton
// (admin-editable web-search provider config for pi_network's web_search tool). ACL for the new
// table is provisioned by the ordinary Django start (database_contract.provision), like
// AiScheduleThinkingAndCsSwitch.
export const aiWebSearchSettingsSchema={version:'teruisi-main-schema-release-v1',additionKind:'AiWebSearchSettings',fromGeneration:165,toGeneration:166,steps:['ai_assistant.0093_web_search_settings']};
export const aiWebSearchSettingsMigrations=['backend/ai_assistant/migrations/0093_web_search_settings.py'];
const finite=[
 {schema:aiWebSearchSettingsSchema,migrations:aiWebSearchSettingsMigrations,recipe:'config/main-schema-releases/ai-0093.json',binder:'ai_web_search_settings_candidate.py',evidence:'ai-0093-evidence.json'},
 {schema:aiScheduleThinkingAndCsSwitchSchema,migrations:aiScheduleThinkingAndCsSwitchMigrations,recipe:'config/main-schema-releases/ai-0091-0092.json',binder:'ai_schedule_thinking_cs_switch_candidate.py',evidence:'ai-0091-0092-evidence.json'},
 {schema:salesSubdivisionEditsSchema,migrations:salesSubdivisionEditsMigrations,recipe:'config/main-schema-releases/sales-0014.json',binder:'sales_subdivision_edits_candidate.py',evidence:'sales-0014-evidence.json'},
 {schema:opsQueryIndexSchema,migrations:opsQueryIndexMigrations,recipe:'config/main-schema-releases/ops-query-index-0162.json',binder:'ops_query_index_candidate.py',evidence:'ops-query-index-0162-evidence.json'},
 {schema:aiUnifiedTasksSchema,migrations:['backend/ai_assistant/migrations/0090_unified_tasks.py'],recipe:'config/main-schema-releases/ai-0090.json',binder:'ai_unified_tasks_candidate.py',evidence:'ai-0090-evidence.json'},
 {schema:aiTaskFeedbackCandidatesSchema,migrations:aiTaskFeedbackCandidatesMigrations,recipe:'config/main-schema-releases/ai-0088-0089.json',binder:'ai_task_feedback_candidates_candidate.py',evidence:'ai-0088-0089-evidence.json'},
 {schema:workflowAutomationSchema,migrations:workflowAutomationMigrations,recipe:'config/main-schema-releases/workflow-0009.json',binder:'workflow_automation_candidate.py',evidence:'workflow-0009-evidence.json'},
 {schema:salesPreflightSchema,migrations:[salesPreflightMigration],recipe:'config/main-schema-releases/sales-0012.json',binder:'sales_preflight_candidate.py',evidence:'sales-0012-evidence.json'},
 {schema:piNativeSchema,migrations:[piNativeMigration],recipe:'config/main-schema-releases/ai-0087.json',binder:'pi_native_candidate.py',evidence:'ai-0087-evidence.json'},
 {schema:piBusinessSchema,migrations:[piBusinessMigration],recipe:'config/main-schema-releases/ai-0086.json',binder:'pi_business_candidate.py',evidence:'ai-0086-evidence.json'},
 {schema:piWorkspaceSchema,migrations:[piWorkspaceMigration],recipe:'config/main-schema-releases/ai-0085.json',binder:'pi_workspace_candidate.py',evidence:'ai-0085-evidence.json'},
 {schema:piAgentSchema,migrations:[piAgentMigration],recipe:'config/main-schema-releases/ai-0084.json',binder:'pi_agent_candidate.py',evidence:'ai-0084-evidence.json'},
 {schema:monitoringSchema,migrations:[monitoringMigration],recipe:monitoringRecipe,binder:'jd_product_monitoring_candidate.py',evidence:'inventory-0016-evidence.json'},
 {schema:tmallSchema,migrations:[monitoringMigration,tmallMigration],recipe:'config/main-schema-releases/inventory-0017.json',binder:'tmall_warehouse_candidate.py',evidence:'inventory-0017-evidence.json'},
 {schema:tmall148Schema,migrations:[tmallMigration],recipe:'config/main-schema-releases/inventory-0017-from148.json',binder:'tmall_warehouse_candidate.py',evidence:'inventory-0017-evidence.json'}
];
function requestSpec(schema){return finite.find(spec=>Object.entries(spec.schema).every(([name,value])=>JSON.stringify(schema?.[name])===JSON.stringify(value)));}
function planSpec(plan){
 const changes=(plan.changes??[]).filter(change=>/\/migrations\/[^/]+\.py$/.test(change.path)||/\/migrations\/[^/]+\.py$/.test(change.before??''));
 const sorted=changes.toSorted((a,b)=>a.path.localeCompare(b.path));
 const spec=finite.find(spec=>JSON.stringify(sorted)===JSON.stringify(spec.migrations.map(path=>({status:'A',path})).toSorted((a,b)=>a.path.localeCompare(b.path))));
 assert.ok(spec,'最新main含新增或改写迁移，尚无对应结构发布包；本次未部署');return spec;
}
/** Pure installed-control capability check, before a preparation dispatch. */
export function assertMainSchemaPlanSupported(plan){return plan.migrate?planSpec(plan).schema:null;}

export const schemaAclContractScripts=Object.freeze({
 AiWebSearchSettings:Object.freeze(['tests/ai166-acl-catalog-boundary.py']),
 AiScheduleThinkingAndCsSwitch:Object.freeze(['tests/ai165-acl-catalog-boundary.py']),
 AiUnifiedTasks:Object.freeze(['tests/ai159-acl-catalog-boundary.py']),
 AiTaskFeedbackCandidates:Object.freeze(['tests/ai158-acl-catalog-boundary.py']),
 PiBusiness:Object.freeze(['tests/pi152-acl-catalog-boundary.py']),
 PiNative:Object.freeze(['tests/pi152-acl-catalog-boundary.py','tests/pi153-acl-catalog-boundary.py'])
});
/** Static, no-database ACL contract gate; runs before a binder can write PREPARED. */
export async function runSchemaAclContract(source,spec,{runtime='D:/teruisi-runtime/django-sales',run=execute,runAcl}={}){
 const scripts=schemaAclContractScripts[spec.schema.additionKind];
 if(!scripts)return null;
 const python=path.join(runtime,'venv/Scripts/python.exe');
 for(const script of scripts){
  try{
   await (runAcl??run)(python,[path.join(source,script)],{cwd:source,env:schemaPreparationEnvironment(),windowsHide:true,timeout:600000,maxBuffer:2*1024*1024});
  }catch(error){
   if(error.code==='ENOENT')throw Error('结构 ACL 契约校验器不可用：'+String(error.message).slice(0,1800));
   throw Error('结构 ACL 契约校验失败：'+String(error.stderr??error.message).slice(0,1800));
  }
 }
 return scripts;
}

export function schemaForRequest(request){
 const schema=request.schemaRelease;
 if(!request.migrate&&!request.releasePlan?.migrate&&!schema&&!request.schemaEvidencePath)return null;
 assert.equal(request.migrate,true,'结构发布必须显式声明迁移');assert.equal(request.releasePlan?.migrate,true,'结构发布范围不一致');
 assert.ok(schema&&typeof schema==='object'&&!Array.isArray(schema),'缺少已审核的结构发布包，请先准备对应迁移材料');
 const spec=requestSpec(schema);assert.ok(spec,'结构发布仅支持已审核的有限父链');
 assert.deepEqual(Object.keys(schema).sort(),[...Object.keys(spec.schema),'recipeSha256','evidencePath','evidenceSha256','validationSha256','codeSha256'].sort(),'结构发布绑定字段不匹配');
 for(const name of ['recipeSha256','evidenceSha256','validationSha256','codeSha256'])assert.match(schema[name]??'',hex,'结构发布摘要无效');
 assert.ok(typeof schema.evidencePath==='string'&&path.isAbsolute(schema.evidencePath),'结构证据必须是绝对路径');
 assert.equal(request.schemaEvidencePath,undefined,'不能套用旧147证据参数');
 assert.ok(request.components?.includes('django'),'结构迁移必须包含后台发布');
 return schema;
}
async function regular(file){
 const resolved=path.resolve(file);let cursor=resolved;
 for(;;){const info=await fs.lstat(cursor);assert.equal(info.isSymbolicLink(),false,'结构发布材料不得使用链接');const parent=path.dirname(cursor);if(parent===cursor)break;cursor=parent;}
 const info=await fs.lstat(resolved);assert.ok(info.isFile()&&info.nlink===1&&info.size<16*1024*1024,'结构发布材料不是有界独立文件');
 return fs.readFile(resolved);
}
function relative(root,name){assert.ok(typeof name==='string'&&!path.isAbsolute(name)&&!name.split(/[\\/]/).some(p=>p==='..'||p==='.'),'结构材料路径越界');const resolved=path.resolve(root,name);assert.ok(resolved.startsWith(path.resolve(root)+path.sep));return resolved;}
export async function readSchemaRecipe(source,plan){
 const spec=planSpec(plan);
 let raw;try{raw=await regular(path.join(source,spec.recipe));}catch(error){if(error.code==='ENOENT')throw Error('迁移缺少已审核发布材料，需要由任务交付迁移包；本次未部署');throw error;}
 const recipe=JSON.parse(raw.toString('utf8'));
 assert.deepEqual(Object.keys(recipe).sort(),['version','additionKind','fromGeneration','toGeneration','steps','stepFiles','validation','validationSha256','codeSha256'].sort(),'结构发布recipe字段不匹配');
 assert.equal(recipe.version,'teruisi-main-schema-recipe-v1');
 for(const name of ['additionKind','fromGeneration','toGeneration','steps'])assert.deepEqual(recipe[name],spec.schema[name],'结构发布recipe不是已审核有限父链');
 assert.deepEqual(Object.keys(recipe.stepFiles).sort(),spec.migrations.toSorted());
 for(const name of spec.migrations){
  const migration=await regular(path.join(source,name));
  const normalized=Buffer.from(migration.toString('utf8').replaceAll('\r\n','\n'));
  assert.ok(!normalized.includes(13),'迁移文件包含独立回车');assert.equal(sha(normalized),recipe.stepFiles[name],'迁移字节与发布材料不一致');
 }
 assert.match(recipe.codeSha256??'',hex);assert.match(recipe.validationSha256??'',hex);
 assert.equal(sha(await regular(relative(source,recipe.validation))),recipe.validationSha256,'隔离迁移验证记录已变化');
 return {recipe,recipeSha256:sha(raw),spec};
}
export function schemaPreparationEnvironment(parent=process.env){
 const allowed=new Set(['PATH','SYSTEMROOT','WINDIR','COMSPEC','TEMP','TMP','APPDATA','LOCALAPPDATA','USERPROFILE','SYSTEMDRIVE']);
 return {...Object.fromEntries(Object.entries(parent).filter(([name])=>allowed.has(name.toUpperCase()))),PYTHONUTF8:'1',PYTHONDONTWRITEBYTECODE:'1'};
}
async function invokeBinder(source,spec,args,{runtime='D:/teruisi-runtime/django-sales',run=execute}={}){
 const python=path.join(runtime,'venv/Scripts/python.exe');
 try{const result=await run(python,[path.join(source,'tools',spec.binder),'--source',source,'--runtime',runtime,'--recipe',path.join(source,spec.recipe),...args],{cwd:source,env:schemaPreparationEnvironment(),windowsHide:true,timeout:600000,maxBuffer:2*1024*1024});return JSON.parse(result.stdout.trim());}
 catch(error){throw Error('结构发布材料校验失败：'+String(error.stderr??error.message).slice(0,1800));}
}
export async function prepareMainSchemaRelease({source,packet,plan},{run,runtime,runAcl}={}){
 const {recipe,recipeSha256,spec}=await readSchemaRecipe(source,plan);
 const requestFile=path.join(packet,'main-release-request.json');
 let previous;
 try{previous=JSON.parse((await regular(requestFile)).toString('utf8'));}catch(error){if(error.code!=='ENOENT')throw error;}
 if(previous){
  assert.equal(previous.mainCommit,plan.headSha);assert.equal(previous.deployedCommit,plan.baseSha);assert.deepEqual(previous.releasePlan,plan);
  await verifyMainSchemaRelease(previous,source,{run,runtime});
  return previous.schemaRelease;
 }
 await runSchemaAclContract(source,spec,{run,runtime,runAcl});
 const directory=path.join(packet,'schema');await fs.mkdir(directory,{recursive:true});
 const evidencePath=path.join(directory,spec.evidence);
 const result=await invokeBinder(source,spec,['--output',evidencePath],{run,runtime});assert.equal(result.status,'bound');
 const evidenceSha256=sha(await regular(evidencePath));assert.equal(result.evidenceSha256,evidenceSha256);
 return {...spec.schema,recipeSha256,evidencePath,evidenceSha256,validationSha256:recipe.validationSha256,codeSha256:recipe.codeSha256};
}
export async function verifyMainSchemaRelease(request,source,options={}){
 const schema=schemaForRequest(request);if(!schema)return null;
 const {recipe,recipeSha256,spec}=await readSchemaRecipe(source,request.releasePlan);
 assert.deepEqual(requestSpec(schema).schema,spec.schema,'请求与迁移范围使用了不同父链');
 assert.equal(schema.recipeSha256,recipeSha256);assert.equal(schema.validationSha256,recipe.validationSha256);assert.equal(schema.codeSha256,recipe.codeSha256);
 assert.equal(path.resolve(schema.evidencePath),path.resolve(source,'..','schema',spec.evidence),'结构证据不属于本次冻结来源');
 assert.equal(sha(await regular(schema.evidencePath)),schema.evidenceSha256,'本次结构发布证据已变化');
 await runSchemaAclContract(source,spec,options);
 const result=await invokeBinder(source,spec,['--check',schema.evidencePath,'--evidence-sha',schema.evidenceSha256],options);assert.equal(result.status,'bound');
 return schema;
}
