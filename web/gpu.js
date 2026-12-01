(() => {
  'use strict';
  const $ = selector => document.querySelector(selector);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  let csrf = '', user = null, config = null, statuses = new Map(), selected = null, mode = 'all', timer = null, refreshing = false, editing = null;
  let agentNodes=[], nodeTasks=[], hubInfo=null, section='gpus', editingNode=null, editingRevision=null;
  const policyDefaults = {max_utilization_percent:5,max_memory_used_mib:1024,min_memory_free_mib:8192,idle_seconds:60};
  const stateNames = {idle:['空闲候选','green'],busy:['使用中','orange'],waiting_idle:['观察空闲中','blue'],unknown:['状态待确认',''],offline:['连接离线','red'],unbound:['尚未绑定',''],disabled:['已停用','']};
  const reasons = {shared_gpu_idle:'共享卡已满足空闲条件',comfyui_queue_idle:'绑定实例当前队列为空',normal_workload_busy:'正常任务正在使用 GPU',normal_workload_memory_in_use:'显存用量仍高于空闲上限',insufficient_free_memory:'剩余显存未达到要求',idle_window_not_reached:'正在累计连续空闲时间',awaiting_new_sample:'等待新的硬件采样',hardware_metrics_missing:'硬件指标不完整',stale_gpu_sample:'硬件样本已过期',comfyui_not_idle:'ComfyUI 正忙或状态暂无法确认',comfyui_not_bound:'请先绑定此 GPU 的 ComfyUI 实例',hardware_monitor_unavailable:'硬件监控暂不可用',disabled:'已暂停探测此 GPU',comfyui_unreachable:'无法连接 ComfyUI',invalid_comfyui_queue:'ComfyUI 队列响应无法确认',nvidia_smi_unavailable:'本机未找到 NVIDIA 采集工具',agent_unreachable:'无法连接远程 Agent',agent_request_rejected:'Agent 未接受监控请求',gpu_probe_failed:'GPU 硬件采集失败',invalid_gpu_sample:'硬件数据格式无法确认',refresh_failed:'状态刷新失败，请重新检查连接'};

  async function api(path, options = {}) {
    const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), 35000);
    try {
      const response = await fetch('/api' + path, {...options, signal:controller.signal, credentials:'same-origin', headers:{...(options.body ? {'Content-Type':'application/json'} : {}), ...(options.method && options.method !== 'GET' ? {'X-CSRF-Token':csrf} : {}), ...options.headers}});
      let body; try {body = await response.json();} catch {body = {};}
      if (!response.ok) {
        const detail = typeof body.detail === 'string' ? body.detail : '请求未完成，请检查输入或稍后重试';
        if (response.status === 401 || response.status === 403) showLogin();
        const error = new Error(detail); error.status = response.status; throw error;
      }
      return body;
    } catch(error) {
      if (error.name === 'AbortError') throw new Error('连接超时，请检查设备或服务网络');
      throw error;
    } finally {clearTimeout(timeout);}
  }

  function toast(message) {$('#toast').textContent = message; $('#toast').hidden = false; clearTimeout(toast.timeout); toast.timeout = setTimeout(() => $('#toast').hidden = true, 5500);}
  function notice(message = '') {$('#page-error').textContent = message; $('#page-error').hidden = !message;}
  function showLogin() {
    user = null; csrf = ''; config = null; statuses.clear(); selected = null; agentNodes=[];nodeTasks=[];hubInfo=null;
    $('#nodes-grid').replaceChildren();$('#hub-panel').replaceChildren();$('#node-tasks').replaceChildren();
    clearTimeout(timer); $('#console-view').hidden = true; $('#login-view').hidden = false;
    $('#gpu-grid').replaceChildren(); $('#detail-panel').replaceChildren(); $('#stats').replaceChildren();
    for (const dialog of document.querySelectorAll('dialog[open]')) dialog.close();
  }
  async function authenticated(data) {
    user = data.user; csrf = data.csrf_token;
    $('#login-error').textContent = ''; $('#login-view').hidden = true; $('#console-view').hidden = false;
    $('#user-name').textContent = user.display_name;
    $('#avatar').textContent = $('#top-avatar').textContent = (user.display_name || 'A').slice(0,1).toUpperCase();
    await loadConfig(); await refresh();
  }
  async function loadConfig() {
    config = await api('/gpu/config');
    config.local_gpus=structuredClone(config.gpus);
    await loadAgents();
    updateNodesFilter();
    render();
  }
  function updateNodesFilter() {
    const prior = $('#node-filter').value;
    const nodes = [...new Set(config.gpus.map(g => g.node_id))].sort();
    $('#node-filter').innerHTML = '<option value="all">全部电脑</option>' + nodes.map(n => `<option value="${esc(n)}">${esc(agentNodes.find(a=>a.id===n)?.name || n)}</option>`).join('');
    if (nodes.includes(prior)) $('#node-filter').value = prior;
    if (!config.gpus.some(g => g.id === selected)) selected = config.gpus[0]?.id || null;
  }
  async function loadAgents() {
    const [nodes,tasks,hub]=await Promise.all([api('/gpu/nodes'),api('/gpu/tasks'),api('/gpu/hub')]);
    agentNodes=nodes.items;nodeTasks=tasks.items;hubInfo=hub;
    if(config){
      config.gpus=[...config.local_gpus,...agentNodes.flatMap(n=>n.gpus.map(g=>({id:g.id,node_id:n.id,gpu_uuid:g.gpu_uuid,mode:g.mode,enabled:g.enabled,
        comfyui_url:g.comfyui_url,monitor_source:g.monitor?.source||null,agent_url:null,shared_policy:g.shared_policy,
        _agent_id:n.id,_mock_enabled:n.capabilities.mock_enabled})))];
    }
  }
  function changeSection(value) {
    section=['gpus','nodes','tasks'].includes(value)?value:'gpus';
    $('#resources-view').hidden=section!=='gpus';$('#nodes-view').hidden=section!=='nodes';$('#tasks-view').hidden=section!=='tasks';
    $('#add-gpu').hidden=section!=='gpus';$('#download-agent').hidden=section!=='nodes';$('#new-node-task').hidden=section!=='tasks';
    $('#breadcrumb-title').textContent=({gpus:'GPU 资源',nodes:'计算节点',tasks:'节点任务'})[section];
    $('#page-title').textContent=({gpus:'GPU 资源',nodes:'计算节点',tasks:'节点任务'})[section];
    $('#page-description').textContent=({gpus:'查看本机和远程设备，配置共享与专用算力。',nodes:'安装 Agent、批准节点，统一管理内网电脑。',tasks:'通过长连接将任务分配给可用节点，跟踪执行与结果。'})[section];
    document.querySelectorAll('[data-section]').forEach(a=>a.classList.toggle('active',a.dataset.section===section));
  }
  function schedule() {
    clearTimeout(timer);
    if (user && $('#auto-refresh').checked) timer = setTimeout(refresh, Math.max(5000,(config?.poll_seconds || 5)*1000));
  }
  async function refresh() {
    if (!user || refreshing) return;
    refreshing = true; $('#refresh').disabled = true;
    try {
      if (!config) await loadConfig();
      else await loadAgents();
      updateNodesFilter();
      const result = await api('/gpu/status');
      if (!user) return;
      statuses = new Map(result.items.map(item => [item.id,item]));
      if (result.revision !== config.revision && !$('#editor').open) await loadConfig();
      notice(result.revision !== config.revision ? '配置已在其他位置更新；当前草稿保留，保存前请重新核对。' : '');
      $('#updated-at').textContent = '最近检查 ' + new Date().toLocaleTimeString('zh-CN',{hour12:false});
      render();
    } catch(error) {
      if (user) {
        notice(error.message + '。尚未获取到的状态不会判为空闲。');
        statuses = new Map((config?.gpus || []).map(g => [g.id,{status:'unknown',error_code:'refresh_failed'}])); render();
      }
    } finally {refreshing = false; $('#refresh').disabled = false; schedule();}
  }
  function statusFor(gpu) {return statuses.get(gpu.id) || {status:gpu.enabled ? 'unknown':'disabled'};}
  function badge(status) {const [text,color] = stateNames[status] || stateNames.unknown; return `<span class="badge ${color}">${text}</span>`;}
  function metric(value, suffix = '') {return typeof value === 'number' && Number.isFinite(value) ? value.toLocaleString('zh-CN',{maximumFractionDigits:1}) + suffix : '—';}
  function percent(value) {return typeof value === 'number' && Number.isFinite(value) ? Math.max(0,Math.min(100,value)) : 0;}
  function render() {
    if (!config || !user) return;
    const gpus = config.gpus;
    const eligible = gpus.filter(g => statusFor(g).dispatch_eligible).length;
    const cards = [['设备总数',gpus.length,'已登记的 GPU','▦'],['共享 GPU',gpus.filter(g=>g.mode==='shared').length,'正常任务与闲时创作复用','⇄'],['ComfyUI 专用',gpus.filter(g=>g.mode==='comfyui').length,'独立绑定 ComfyUI 实例','◫'],['空闲候选',eligible,'满足当前派发条件','◷']];
    $('#stats').innerHTML = cards.map(([label,value,description,icon]) => `<div class="stat"><div class="stat-label">${label}<span class="stat-icon">${icon}</span></div><strong>${value}</strong><small>${description}</small></div>`).join('');
    $('#gpu-count').textContent = gpus.length;
    const visible = gpus.filter(g => (mode==='all'||g.mode===mode) && ($('#node-filter').value==='all'||g.node_id===$('#node-filter').value));
    if (!visible.length) {
      $('#gpu-grid').innerHTML = `<div class="empty"><span class="empty-icon">▦</span><h3>${gpus.length ? '没有符合筛选的设备' : '从第一张 GPU 开始'}</h3><p>${gpus.length ? '更换使用方式或电脑筛选，查看其他设备。' : '登记电脑、GPU UUID 和实例地址，即可查看真实状态。支持共享卡和 ComfyUI 专用卡。'}</p>${gpus.length ? '' : '<button class="button primary" data-add>＋ 添加 GPU</button>'}</div>`;
    } else {
      $('#gpu-grid').innerHTML = visible.map(g => {
        const s=statusFor(g), hw=s.hardware || {}, memory=typeof hw.memory_total_mib==='number' && hw.memory_total_mib>0 ? hw.memory_used_mib/hw.memory_total_mib*100 : null;
        return `<button class="gpu-card ${g.id===selected?'selected':''}" data-gpu="${esc(g.id)}" aria-label="查看 ${esc(g.id)}"><div class="card-top"><span class="gpu-symbol" aria-hidden="true">▦</span>${badge(s.status)}</div><h3>${esc(g.id)}</h3><div class="card-node">${esc(g.node_id)} · ${hw.mock ? '模拟数据' : '设备监控'}</div><div class="mode-label"><span>${g.mode==='shared'?'⇄ 共享 GPU':'◫ ComfyUI 专用'}</span>${hw.name ? esc(hw.name) : ''}</div><div class="meter-label"><span>GPU 利用率</span><strong>${metric(hw.utilization_percent,'%')}</strong></div><div class="meter"><span style="width:${percent(hw.utilization_percent)}%"></span></div><div class="meter-label"><span>显存用量</span><strong>${metric(hw.memory_used_mib)} / ${metric(hw.memory_total_mib)} MiB</strong></div><div class="meter memory"><span style="width:${percent(memory)}%"></span></div><div class="card-bottom"><span>${s.queue ? `运行 ${s.queue.running} · 等待 ${s.queue.pending}` : g.comfyui_url ? '等待实例检查' : '尚未绑定实例'}</span><b>查看详情 →</b></div></button>`;
      }).join('');
    }
    renderDetail();
    renderNodes();renderTasks();
  }
  function renderDetail() {
    const g=config?.gpus.find(g=>g.id===selected);
    if (!g) {$('#detail-panel').innerHTML='<h2>设备详情</h2><div class="detail-empty">登记 GPU 后，可在此查看连接状态、使用方式和空闲阈值。</div><div class="detail-callout">共享卡：忙时处理正常任务，持续空闲后参与创作候选。<br><br>专用卡：固定绑定 ComfyUI，按实例队列监控。</div>'; return;}
    const s=statusFor(g), hw=s.hardware || {}, p=g.shared_policy;
    const reason=reasons[s.error_code] || reasons[s.eligibility_reason] || '等待设备返回状态';
    $('#detail-panel').innerHTML=`<h2>设备详情</h2>${badge(s.status)}<h3 class="detail-device">${esc(g.id)}</h3><p class="detail-node">${esc(g.node_id)}${hw.mock ? ' · MOCK 测试' : ''}</p><div class="detail-label">GPU UUID</div><div class="detail-value">${esc(g.gpu_uuid)}</div><div class="detail-label">使用方式</div><div class="detail-value">${g.mode==='shared'?'共享 GPU · 闲时复用':'ComfyUI 专用 GPU'}</div><div class="detail-label">COMFYUI</div><div class="detail-value">${esc(g.comfyui_url || '尚未绑定')}</div><div class="detail-label">硬件监控</div><div class="detail-value">${esc(({nvidia_smi:'本机 nvidia-smi',remote:'远程 GPU Agent',mock:'Mock 模拟数据'})[g.monitor_source] || '仅查询实例队列')}</div>${g.agent_url?`<div class="detail-value">${esc(g.agent_url)}</div>`:''}<div class="detail-row"><span>温度</span><b>${metric(hw.temperature_c,' °C')}</b></div>${g.mode==='shared'?`<div class="detail-label">空闲条件</div><div class="detail-row"><span>利用率上限</span><b>${metric(p.max_utilization_percent,'%')}</b></div><div class="detail-row"><span>显存用量上限</span><b>${metric(p.max_memory_used_mib)} MiB</b></div><div class="detail-row"><span>剩余显存下限</span><b>${metric(p.min_memory_free_mib)} MiB</b></div><div class="detail-row"><span>连续空闲要求</span><b>${metric(p.idle_seconds,' 秒')}</b></div><div class="detail-row"><span>已观察空闲</span><b>${metric(s.idle_for_seconds,' 秒')}</b></div>`:''}<div class="detail-callout">${esc(reason)}${s.dispatch_eligible ? '<br>检测通过；尚未预留 GPU 或派发任务。' : ''}</div><button class="button" id="edit-selected">⚙ 配置此 GPU</button>`;
  }

  const form = $('#gpu-form'), field = name => form.elements.namedItem(name);
  function openEditor(id = null) {
    if (!config) return;
    editing = id; const g=config.gpus.find(g=>g.id===id);
    editingNode=g?._agent_id||null;
    editingRevision=editingNode?agentNodes.find(n=>n.id===editingNode)?.revision:null;
    form.reset(); $('#form-error').textContent=''; $('#editor-title').textContent=g?'配置 GPU':'添加 GPU'; $('#delete-gpu').hidden=!g||!!editingNode;
    const values=g || {id:'',node_id:'',gpu_uuid:'',mode:'comfyui',enabled:true,comfyui_url:'',monitor_source:'',agent_url:'',shared_policy:policyDefaults};
    for (const name of ['id','node_id','gpu_uuid','mode','comfyui_url','monitor_source','agent_url']) field(name).value=values[name] || '';
    field('id').disabled=!!g; field('enabled').checked=values.enabled;
    for (const name of Object.keys(policyDefaults)) field(name).value=values.shared_policy[name];
    $('#mock-option').hidden=editingNode?!g._mock_enabled:!config.mock_enabled;
    field('monitor_source').querySelector('option[value="remote"]').hidden=!!editingNode;
    syncEditor(); $('#editor').showModal();
  }
  function syncEditor() {
    const shared=field('mode').value==='shared';
    if (shared && !field('monitor_source').value) field('monitor_source').value='nvidia_smi';
    $('#shared-fields').hidden=!shared;
    field('comfyui_url').required=!shared;
    $('#comfy-help').textContent=shared?'可暂不绑定；绑定后还须满足持续空闲条件，才进入候选。':'填写该 GPU 对应的独立实例地址。';
    const remote=field('monitor_source').value==='remote';
    $('#agent-field').hidden=!remote; field('agent_url').required=remote; field('agent_url').disabled=!remote;
    $('#monitor-help').textContent=editingNode?'指标由该电脑的 Agent 本机采集。ComfyUI 地址请使用节点本机可达的地址（通常为 127.0.0.1）。':shared?'共享卡必须采集硬件状态；只看 ComfyUI 队列不能判断正常任务占用。':'专用卡可仅通过 ComfyUI 队列监控。';
  }
  function formGpu() {
    const g={};
    for (const name of ['id','node_id','gpu_uuid','mode']) g[name]=field(name).value.trim();
    for (const name of ['comfyui_url','monitor_source']) g[name]=field(name).value.trim() || null;
    g.agent_url=g.monitor_source==='remote' ? field('agent_url').value.trim() || null : null;
    g.enabled=field('enabled').checked;
    g.shared_policy=Object.fromEntries(Object.keys(policyDefaults).map(name=>[name,Number(field(name).value)]));
    return g;
  }
  async function persist(gpus) {
    if(editingNode){
      const node=agentNodes.find(n=>n.id===editingNode);
      const ids=new Set(node.gpus.map(g=>g.id));
      const values=gpus.filter(g=>ids.has(g.id)).map(g=>{
        const prior=node.gpus.find(v=>v.gpu_uuid===g.gpu_uuid);
        const monitor=g.monitor_source?{...(prior?.monitor||{}),source:g.monitor_source}:null;
        return {id:g.id,node_id:node.id,gpu_uuid:g.gpu_uuid,mode:g.mode,enabled:g.enabled,comfyui_url:g.comfyui_url,monitor,shared_policy:g.shared_policy};
      });
      await api('/gpu/nodes/'+node.id+'/config',{method:'PUT',body:JSON.stringify({revision:editingRevision,enabled:node.enabled,gpus:values})});
    }else{
      const managed=new Set(agentNodes.flatMap(n=>n.gpus.map(g=>g.id)));
      await api('/gpu/config',{method:'PUT',body:JSON.stringify({revision:config.revision,gpus:gpus.filter(g=>!managed.has(g.id)),poll_seconds:config.poll_seconds})});
    }
    selected=gpus.some(g=>g.id===selected)?selected:gpus[0]?.id||null;
    $('#confirm-delete').close(); $('#editor').close();
    await loadConfig(); await refresh();
    toast(editingNode?'配置已保存，等待节点确认生效；运行中的任务会先完成。':'本地监控配置已保存；独立执行服务需重新载入配置。');
  }

  function renderNodes(){
    if(!hubInfo)return;
    $('#hub-panel').innerHTML=`<div><span class="eyebrow">LAN AGENT HUB</span><h2>内网节点中心</h2><p>${hubInfo.discovery_enabled?'自动发现公告已启用':'自动发现暂不可用，可指定中心地址'} · 心跳 ${hubInfo.heartbeat_seconds} 秒 · 异常 ${hubInfo.unresponsive_seconds} 秒 · 离线 ${hubInfo.offline_seconds} 秒</p><div class="hub-addresses">${hubInfo.addresses.map(a=>`<code>ws://${esc(a)}:4175${esc(hubInfo.socket_path)}</code>`).join('')}</div><details><summary>中心指纹与接入说明</summary><code class="fingerprint">${esc(hubInfo.fingerprint)}</code><p>安装包已绑定此中心指纹。每台电脑解压后安装 Agent，新节点连接后需要批准；本机也通过同一 Agent 管理。跨网段或组播受限时，在 agent.yaml 中填写中心地址。</p><a class="button" href="/api/gpu/agents/bootstrap">仅下载节点配置</a></details></div>`;
    const stateLabel={pending:'待批准',revoked:'已撤销',online:'在线',offline:'离线',unresponsive:'心跳异常',disconnected:'连接断开'};
    $('#nodes-grid').innerHTML=agentNodes.length?agentNodes.map(n=>`<article class="node-card"><div class="node-head"><div><span class="node-symbol">◫</span><h2>${esc(n.name)}</h2><p>${esc(n.platform)} · ${n.gpus.length} 张 GPU</p></div><span class="badge ${n.state==='online'?'green':n.state==='pending'?'orange':''}">${stateLabel[n.state]||esc(n.state)}</span></div><div class="node-meta"><span>节点身份</span><code>${esc(n.id)}</code><span>配对指纹</span><code>${esc(n.fingerprint.slice(0,24))}…</code><span>最近心跳</span><b>${new Date(n.last_seen*1000).toLocaleTimeString('zh-CN',{hour12:false})}</b><span>配置状态</span><b>${n.applied_revision===n.revision?'已生效 v'+n.revision:'等待节点应用 v'+n.revision}</b></div>${n.config_error?`<p class="node-warning">节点尚未应用：${esc(n.config_error)}</p>`:''}<div class="node-actions">${!n.approved?`<button class="button primary" data-approve="${n.id}">批准此节点</button>`:`<button class="button" data-pause="${n.id}">${n.enabled?'暂停接单':'恢复接单'}</button><button class="button" data-node-gpus="${n.id}">查看 GPU</button><button class="button danger" data-revoke="${n.id}">撤销批准</button>`}</div>${n.capabilities.provider==='no_supported_gpu'?'<p class="subtle">未发现支持的 NVIDIA GPU；节点可保持在线，不分配 GPU 任务。</p>':''}</article>`).join(''):'<div class="empty"><span class="empty-icon">◫</span><h3>等待第一台电脑接入</h3><p>下载 Agent 安装包，在每台电脑上安装。Agent 会自动发现此中心并登记；网络不支持发现时可填写上方中心地址。</p></div>';
  }
  function renderTasks(){
    const labels={queued:'排队中',assigned:'已分配',accepted:'已接单',running:'运行中',collecting:'上传结果',uncertain:'需要核对',succeeded:'已完成',failed:'失败',cancelled:'已取消',rejected:'已拒绝',cancel_requested:'取消待确认'};
    $('#node-tasks').innerHTML=nodeTasks.length?nodeTasks.map(t=>`<article class="task-card"><div class="task-top"><div><h3>${esc(t.workflow)} <small>${esc(t.id.slice(0,8))}</small></h3><p>${esc(agentNodes.find(n=>n.id===t.node_id)?.name || '等待匹配节点')} · ${esc(t.gpu_uuid || '等待匹配 GPU')}</p></div><span class="badge ${t.status==='succeeded'?'green':t.status==='failed'?'red':'blue'}">${labels[t.status]||esc(t.status)}</span></div><p class="task-stage">${esc(t.progress?.stage || '等待可用、已批准且版本匹配的节点')}</p><div class="task-actions">${(t.result?.artifacts||[]).map(a=>`<a class="button" href="${esc(a.download_url)}">下载 ${esc(a.filename)}</a>`).join('')}${!['succeeded','failed','cancelled','rejected','cancel_requested'].includes(t.status)?`<button class="button" data-cancel-task="${t.id}">请求取消</button>`:''}</div></article>`).join(''):'<div class="empty"><span class="empty-icon">☷</span><h3>还没有节点任务</h3><p>节点批准并具备工作流能力后，可创建任务。暂时没有可用 GPU 时，任务会保留在队列中。</p></div>';
  }
  $('#login-form').addEventListener('submit',async event=>{
    event.preventDefault(); const button=event.submitter; button.disabled=true; $('#login-error').textContent='';
    try {const data=new FormData(event.target); await authenticated(await api('/auth/login',{method:'POST',body:JSON.stringify(Object.fromEntries(data))})); event.target.reset();}
    catch(error){if(user) notice(error.message); else $('#login-error').textContent=error.message;}
    finally{button.disabled=false;}
  });
  $('#logout').onclick=async()=>{try{await api('/auth/logout',{method:'POST'});showLogin();}catch(error){toast(error.message);}};
  $('#refresh').onclick=refresh;
  $('#auto-refresh').onchange=schedule;
  $('#add-gpu').onclick=()=>openEditor();
  $('#node-filter').onchange=render;
  document.querySelectorAll('[data-mode]').forEach(button=>button.onclick=()=>{mode=button.dataset.mode;document.querySelectorAll('[data-mode]').forEach(b=>b.classList.toggle('selected',b===button));render();});
  $('#gpu-grid').onclick=event=>{const card=event.target.closest('[data-gpu]');if(card){selected=card.dataset.gpu;render();}if(event.target.closest('[data-add]'))openEditor();};
  $('#detail-panel').onclick=event=>{if(event.target.closest('#edit-selected'))openEditor(selected);};
  $('#close-editor').onclick=$('#cancel-editor').onclick=()=>$('#editor').close();
  field('mode').forEach(radio=>radio.onchange=syncEditor); field('monitor_source').onchange=syncEditor;
  form.addEventListener('submit',async event=>{
    event.preventDefault(); if(!form.reportValidity())return;
    $('#save-gpu').disabled=true; $('#form-error').textContent='';
    try{
      const gpu=formGpu();
      if(gpu.mode==='shared'&&!gpu.monitor_source)throw new Error('共享 GPU 必须配置硬件监控来源');
      const gpus=structuredClone(config.gpus);
      if(editing){const index=gpus.findIndex(g=>g.id===editing);gpus[index]=gpu;}
      else{if(gpus.some(g=>g.id===gpu.id))throw new Error('设备标识已存在');gpus.push(gpu);}
      selected=gpu.id; await persist(gpus);
    }catch(error){$('#form-error').textContent=error.message;}
    finally{$('#save-gpu').disabled=false;}
  });
  $('#delete-gpu').onclick=()=>$('#confirm-delete').showModal();
  $('#cancel-delete').onclick=()=>$('#confirm-delete').close();
  $('#confirm-delete-button').onclick=async()=>{const button=$('#confirm-delete-button');button.disabled=true;try{await persist(config.gpus.filter(g=>g.id!==editing));}catch(error){$('#confirm-delete').close();$('#form-error').textContent=error.message;}finally{button.disabled=false;}};
  document.querySelectorAll('[data-section]').forEach(a=>a.onclick=()=>changeSection(a.dataset.section));
  $('#nodes-grid').onclick=async event=>{
    const button=event.target.closest('button');if(!button)return;
    const id=button.dataset.approve||button.dataset.pause||button.dataset.revoke||button.dataset.nodeGpus;
    const n=agentNodes.find(n=>n.id===id);if(!n)return;
    if(button.dataset.nodeGpus){changeSection('gpus');$('#node-filter').value=n.id;render();return;}
    button.disabled=true;
    try{
      if(button.dataset.pause)await api('/gpu/nodes/'+id+'/config',{method:'PUT',body:JSON.stringify({revision:n.revision,enabled:!n.enabled,gpus:n.gpus})});
      else await api('/gpu/nodes/'+id+'/approval',{method:'POST',body:JSON.stringify({approved:!!button.dataset.approve})});
      await refresh();toast('节点设置已保存，等待 Agent 确认。');
    }catch(error){notice(error.message);}finally{button.disabled=false;}
  };
  function taskWorkflows(){
    const id=$('#task-node').value;
    const nodes=agentNodes.filter(n=>n.approved&&(!id||n.id===id));
    const workflows=[...new Set(nodes.flatMap(n=>Object.keys(n.capabilities.workflows||{})))].sort();
    $('#task-workflow').innerHTML=workflows.map(w=>`<option value="${esc(w)}">${esc(w)}${w==='mock-v1'?'（JSON 模拟测试）':''}</option>`).join('');
  }
  $('#new-node-task').onclick=()=>{
    $('#task-node').innerHTML='<option value="">自动选择可用节点</option>'+agentNodes.filter(n=>n.approved).map(n=>`<option value="${n.id}">${esc(n.name)}</option>`).join('');
    $('#task-error').textContent='';taskWorkflows();$('#task-editor').showModal();
  };
  $('#task-node').onchange=taskWorkflows;
  $('#close-task').onclick=$('#cancel-task-editor').onclick=()=>$('#task-editor').close();
  $('#node-task-form').onsubmit=async event=>{
    event.preventDefault();const button=$('#submit-node-task');button.disabled=true;
    try{
      const parameters=JSON.parse($('#task-parameters').value);
      if(!parameters||Array.isArray(parameters)||typeof parameters!=='object')throw new Error('参数必须是 JSON 对象');
      const random=Array.from(crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join('');
      await api('/gpu/tasks',{method:'POST',body:JSON.stringify({workflow:$('#task-workflow').value,parameters,node_id:$('#task-node').value||null,idempotency_key:random})});
      $('#task-editor').close();await refresh();toast('任务已加入持久队列。');
    }catch(error){$('#task-error').textContent=error.message;}finally{button.disabled=false;}
  };
  $('#node-tasks').onclick=async event=>{const button=event.target.closest('[data-cancel-task]');if(!button)return;button.disabled=true;try{await api('/gpu/tasks/'+button.dataset.cancelTask+'/cancel',{method:'POST'});await refresh();}catch(error){notice(error.message);}finally{button.disabled=false;}};
  changeSection(location.hash.slice(1));
  api('/auth/me').then(authenticated).catch(error=>{if(user)notice(error.message);else showLogin();});
})();
