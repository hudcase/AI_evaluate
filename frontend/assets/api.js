// api.js — 接口封装
const BASE = '';

async function req(method, path, body) {
  const opt = { method, headers: { 'Content-Type': 'application/json' } };
  if (body !== undefined) opt.body = JSON.stringify(body);
  const r = await fetch(BASE + path, opt);
  let js = {};
  try { js = await r.json(); } catch (e) { /* 非 JSON */ }
  if (!r.ok || js.ok === false) {
    const err = (js && js.error) || { code: 'HTTP_' + r.status, message: r.statusText };
    const e = new Error(err.message || '请求失败');
    e.code = err.code; e.detail = err.detail; e.status = r.status;
    throw e;
  }
  return js.data;
}

export const api = {
  get: (p) => req('GET', p),
  post: (p, b) => req('POST', p, b === undefined ? {} : b),
  put: (p, b) => req('PUT', p, b),
  del: (p) => req('DELETE', p),
  delBody: (p, b) => req('DELETE', p, b),

  /** 批量上传：FormData + XHR（要进度条，fetch 拿不到上传进度） */
  upload: (sid, fileList, opts = {}) => new Promise((resolve, reject) => {
    const fd = new FormData();
    Array.from(fileList).forEach((f) => fd.append('files', f, f.name));
    if (opts.kind) fd.append('kind', opts.kind);
    if (opts.role) fd.append('role', opts.role);
    fd.append('auto', opts.auto === false ? '0' : '1');
    if (opts.steps) fd.append('steps', opts.steps);
    const xhr = new XMLHttpRequest();
    xhr.open('POST', `/api/sessions/${sid}/assets/upload`);
    if (opts.onProgress) {
      xhr.upload.onprogress = (e) => { if (e.lengthComputable) opts.onProgress(e.loaded / e.total); };
    }
    xhr.onload = () => {
      let js = {};
      try { js = JSON.parse(xhr.responseText); } catch (e) { /* 非 JSON */ }
      if (!js.ok) {
        const er = js.error || { message: '上传失败 HTTP ' + xhr.status };
        const e2 = new Error(er.message);
        e2.code = er.code; e2.detail = er.detail; e2.status = xhr.status;
        reject(e2);
      } else { resolve(js.data); }
    };
    xhr.onerror = () => reject(new Error('上传中断（网络或服务异常）'));
    xhr.send(fd);
  }),

  health: () => api.get('/api/health'),
  capabilities: () => api.get('/api/capabilities'),
  ontology: () => api.get('/api/ontology'),
  ontoClass: (cid) => api.get('/api/ontology/classes/' + cid),
  indicators: (domain) => api.get('/api/ontology/indicators' + (domain ? '?domain=' + domain : '')),
  terms: () => api.get('/api/ontology/terms'),
  validate: (sid) => api.get('/api/ontology/validate' + (sid ? '?session=' + sid : '')),
  graph: (cid, id, depth = 1) => api.get(`/api/ontology/graph?class=${cid}&id=${id}&depth=${depth}`),
  reloadOntology: () => api.post('/api/ontology/reload'),

  entities: (cid, q = '') => api.get('/api/entities/' + cid + (q ? '?' + q : '')),
  entity: (cid, id) => api.get(`/api/entities/${cid}/${id}`),
  create: (cid, body) => api.post('/api/entities/' + cid, body),
  update: (cid, id, body) => api.put(`/api/entities/${cid}/${id}`, body),
  remove: (cid, id) => api.del(`/api/entities/${cid}/${id}`),

  // 课程：建档 / 场次关联 / 整体汇总
  courses: (q = '') => api.get('/api/courses' + (q ? '?' + q : '')),
  course: (cid) => api.get(`/api/courses/${cid}`),
  courseCreate: (body) => api.post('/api/courses', body),
  courseEval: (cid, domain) => api.post(`/api/courses/${cid}/evaluate`, domain ? { domain } : {}),
  courseResults: (cid, domain) => api.get(`/api/courses/${cid}/results${domain ? '?domain=' + domain : ''}`),
  courseAttach: (cid, sessionIds, action) => api.post(`/api/courses/${cid}/sessions`, { session_ids: sessionIds, action }),

  sessions: (q = '') => api.get('/api/sessions' + (q ? '?' + q : '')),
  overview: (sid) => api.get(`/api/sessions/${sid}/overview`),  readiness: (sid, domain) => api.get(`/api/sessions/${sid}/readiness?domain=${domain}`),
  evaluate: (sid, domain) => api.post(`/api/sessions/${sid}/evaluate`, { domain }),
  // 一键全流程：预处理 → 转写（缺则自动上云 ASR）→ 自动判级 → 聚焦时段 → 逐项判定 → 评价
  // 默认起后台任务并轮询进度：缺转写时要真跑云端 ASR，几分钟都可能，不能同步等。
  autoFlowStart: (sid, domain, force, asr) =>
    api.post(`/api/sessions/${sid}/auto-evaluate`, { domain, force: !!force, asr: asr !== false }),
  autoFlowJob: (sid, jid) => api.get(`/api/sessions/${sid}/auto-evaluate/${jid}`),
  autoEvaluate: (sid, domain, force) => api.post(`/api/sessions/${sid}/auto-evaluate`,
    { domain, force: !!force, sync: true }),
  results: (sid, domain) => api.get(`/api/sessions/${sid}/results${domain ? '?domain=' + domain : ''}`),
  inputs: (sid, ind, domain) => api.get(`/api/sessions/${sid}/inputs?` +
    new URLSearchParams({ ...(domain ? { domain } : {}), ...(ind ? { indicator: ind } : {}) }).toString()),
  saveInput: (sid, body) => api.post(`/api/sessions/${sid}/inputs`, body),
  saveInputs: (sid, body) => api.post(`/api/sessions/${sid}/inputs/bulk`, body),
  preprocess: (sid, aid, steps) => api.post(`/api/sessions/${sid}/assets/${aid}/preprocess`, { steps }),
  registerAssets: (sid, body) => api.post(`/api/sessions/${sid}/assets`, body),
  preprocessBatch: (sid, ids, steps) => api.post(`/api/sessions/${sid}/assets/preprocess`, { ids, steps }),
  deleteAssets: (sid, ids, opts = {}) => api.delBody(`/api/sessions/${sid}/assets`, { ids, ...opts }),

  cloudStatus: () => api.get('/api/cloud/status'),
  cloudPayload: (sid, module, domain) => api.get(`/api/sessions/${sid}/cloud/payload?module=${module}&domain=${domain || 'video'}`),
  cloudTasks: (sid) => api.get('/api/cloud/tasks' + (sid ? '?session_id=' + sid : '')),
  cloudCreate: (body) => api.post('/api/cloud/tasks', body),
  cloudResult: (tid, body) => api.post(`/api/cloud/tasks/${tid}/result`, body),
  cloudCancel: (tid) => api.post(`/api/cloud/tasks/${tid}/cancel`),
  cloudSend: (tid) => api.post(`/api/cloud/tasks/${tid}/send`),
  retrieval: (sid) => api.get(`/api/sessions/${sid}/retrieval`),
  // 音频 A：目标/检查点等级证据、聚焦时段、自动判级
  audioA: (sid) => api.get(`/api/sessions/${sid}/audio/a`),
  saveAGrades: (sid, items) => api.post(`/api/sessions/${sid}/audio/a/grades`, { items }),
  saveASegments: (sid, segments) => api.post(`/api/sessions/${sid}/audio/a/segments`, { segments }),
  suggestASegments: (sid, windowS) => api.get(`/api/sessions/${sid}/audio/a/segments/suggest${windowS ? `?window_s=${windowS}` : ''}`),
  audioUnits: (sid, code) => api.get(`/api/sessions/${sid}/audio/units${code ? `?indicator=${code}` : ''}`),
  suggestAudioUnits: (sid, code) => api.get(`/api/sessions/${sid}/audio/units/suggest?indicator_code=${code}`),
  saveAudioUnits: (sid, indicatorCode, units) => api.post(`/api/sessions/${sid}/audio/units`, { indicator_code: indicatorCode, units }),
  runAAuto: (sid) => api.post(`/api/sessions/${sid}/audio/a/auto`),
  slides: (sid) => api.get(`/api/sessions/${sid}/slides`),
  channels: () => api.get('/api/channels'),
  setChannel: (module, channel) => api.post('/api/channels', { module, channel }),
  transcript: (sid, aid, body) => api.post(`/api/sessions/${sid}/assets/${aid}/transcript`, body),
  transcripts: (sid) => api.get(`/api/sessions/${sid}/transcripts`),
  checkTranscript: (sid, tid, state) => api.post(`/api/sessions/${sid}/transcripts/${tid}/check`, { state }),
  manifest: (sid) => api.get(`/api/sessions/${sid}/manifest`),
  review: (sid, body) => api.post(`/api/sessions/${sid}/review`, body),
  publish: (sid, domain) => api.post(`/api/sessions/${sid}/publish`, { domain }),
  withdraw: (sid, domain) => api.post(`/api/sessions/${sid}/withdraw`, { domain }),
  approveRoi: (sid, body) => api.post(`/api/sessions/${sid}/roi/approve`, body),
  segments: (sid) => api.get(`/api/sessions/${sid}/segments`),

  stats: () => api.get('/api/stats'),
  dbInfo: () => api.get('/api/db/info'),
  dbTables: () => api.get('/api/db/tables'),
  dbRows: (t, limit = 50, offset = 0) => api.get(`/api/db/tables/${t}/rows?limit=${limit}&offset=${offset}`),
};
