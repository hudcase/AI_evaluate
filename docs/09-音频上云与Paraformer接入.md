# 09 · 音频上云与 Paraformer 接入

> 一句话：**本机只产出 16 kHz 单声道副本，送 Paraformer（云端整段优先、自建切片），回来的句子
> 补时码偏移、按机位角色标师生，落成「候选转写」等复核。** 云端只做识别，不做判定；候选不参与计分。

对应代码：`backend/services/cloud_asr.py`（发送器）+ `backend/services/cloud.py`（任务与落库）。
验证：`backend/tools/verify_asr_chain.py`（端到端）+ `backend/tests/smoke.py::cloud_send_guard`（边界）。

---

## 一、为什么是 Paraformer

技术路线 v3.0 §5.1 已把选型理由写死，这里只重复三条与本模块实现直接相关的：

| 结论 | 对实现的要求 |
| --- | --- |
| CTC / 非自回归，**忠实保留说错的话** | 不能加"语言模型纠错"后处理，识别错字照录，交给复核人判 |
| 直接输出**字级时间戳** | 必须能接 `timestamp` 字段，自己聚成句级（不引强制对齐） |
| 中文 CER 约 4.56%，0.2B 参数 | 性价比路线；精度优先时同接口可换 FireRedASR |

同时它解决了一个评估场景的硬需求：B1 停顿定位、B6 问答窗口、C1 念读比对都要求**句级时码**，
而 Paraformer 的 `timestamp` 正好给到字级。

---

## 二、两条后端路线，选一条

发送器把"送"这一层抽掉了，`provider` 决定走哪条。两者归一化后形状一致，
上层（任务状态机、候选转写落库）完全不用改。

| | **funasr（推荐）** | **dashscope** |
| --- | --- | --- |
| 形态 | 自建 `funasr-server`，OpenAI 兼容接口 | 阿里云百炼 paraformer-v2，异步任务 |
| 传输 | multipart **直传文件** | 只收 `file_urls`，**必须先落公网/内网可读 URL** |
| 数据边界 | 派生音频不出校（内网） | 音频出校，进第三方云 |
| 额外依赖 | 一台有 GPU（或 CPU）的机器 + torch | 阿里云账号 + OSS + 按量计费 |
| 失败点 | 服务没起、模型没下、显存不够 | URL 不可达、任务超时、结果链接过期 |
| 适用 | 评审演示、校内私有化 | 没有 GPU 服务器、能接受出境 |

> 默认走 funasr。**dashscope 分支在 `ONTO_ASR_FILE_BASE` 没配时直接拒绝**，不会"假装上传成功"——
> 那是最容易被误认为已接通的一种假成功。

---

## 三、数据流

```
场次媒资 (4K / 48k 原档)
   │  ① 预处理 audio 步骤（ffmpeg，本地）
   ▼
data/derived/<asset_code>/audio16k.wav        16 kHz 单声道 16-bit（≈32 kB/s）
   │  ② 门禁：manifest「16 kHz 单声道副本」必须 ok
   │  ③ 发送形态（见 §3.1）：
   │     dashscope → 整段一次送（whole.wav，硬链接进切片目录）
   │     自建 funasr / 整段失败 → ffmpeg -ss/-t 切 300 s 一片（≈9.6 MB）
   ▼
data/derived/<asset_code>/asr_chunks/<hint>/{whole.wav | chunk_000.wav …}
   │  ④ 逐片 POST（funasr 直传 / dashscope 先换 URL）
   ▼
{segments[] | sentence_info[] | timestamp[] + text}
   │  ⑤ 归一化 + 时码加偏移（切片时片 i 的句子 + t0；整段则原样，绝不二次偏移）
   │  ⑥ 角色映射：role=teacher_mic → 整轨教师；room_mic（双轨时）→ 整轨学员
   ▼
Transcript(state=候选) + Utterance[]   ← 走 perception.transcript.ingest，与手工导入同一条路
   │  ⑦ 复核页「核对通过」后 state=已核对，才进计分
   ▼
audio B1 / B4 / B6、video C1
```

### 3.1 整段优先还是切片：按后端分，不按习惯分

| | 整段（1 次请求） | 切片（N 次请求） |
| --- | --- | --- |
| 说话人聚类 | 全程一次聚类，簇编号连续 | **每片各自聚类**，簇号跨片不一致 |
| 句边界 | 停顿跨片也不断 | 片边界切断句子，出现两个短句 |
| 时码 | 直接是绝对时码，不加偏移 | 每片 + `t0` 偏移 |
| 失败代价 | 一次失败全丢（可重试） | 单片刻重试，其余保留 |
| 内存/超时 | 173 MB 整块进内存 | 9.6 MB/片，稳 |

默认策略（`ONTO_ASR_WHOLE=auto`）：

- **dashscope**：单文件支持 12 h / 2 GB → **整段优先**，超限或失败才退化为切片，退化时在
  `warnings` 与任务日志里明确写「整段提交未成功（原因），退回 300 s 切片重试」，不静默换路。
- **自建 funasr**：multipart 是整块读进内存的，173 MB 的 90 分钟音频会把内存与单片超时一起顶爆
  → **默认切片**。确实要整段就显式 `ONTO_ASR_WHOLE=always`，并自己确认服务端内存。
- `never`：无条件切片（排障、对齐旧行为时用）。

整段与切片在返回体里都有标记：`audio.mode = whole | chunked`，`chunks[]` 里整段那条是
`{"chunk":0,"mode":"whole",...}`。**看任务详情就知道这次到底发了几次请求**——计费按请求次数核。

整段的轮询上限不跟片级超时走：`max(ASR_TIMEOUT, 120 + 时长/10)`，90 分钟约 660 s。
用 180 s 去等整段必然误判超时，然后白白退化成分片。

---

## 四、操作流程（照着做）

### 步骤 0：起一个 Paraformer 服务

**funasr-server（推荐）**

```bash
# 服务端机器（有 GPU 用 cuda，纯 CPU 改 cpu，慢 5–10 倍）
python -m pip install torch torchaudio
python -m pip install funasr fastapi uvicorn python-multipart
funasr-server --host 0.0.0.0 --port 8000 --model paraformer --device cuda
```

`--model paraformer` 加载的是 `paraformer-zh + FSMN-VAD + CT 标点` 三件套。
要说话人分离再加 `spk=true` 请求参数（后端需 CAM++ 权重）——**双轨录音不需要它**，见步骤 5。

自检：

```bash
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/v1/audio/transcriptions \
     -F file=@sample.wav -F model=paraformer -F response_format=verbose_json
```

**本机自建（需自备 funasr 兼容服务）**

> **2026-12-08 起本包不再内置本机转写引擎**：原 `backend/tools/local_asr_server.py`
> （sherpa-onnx paraformer-zh int8 + CT-transformer + pyannote/CAM++）与
> `services/local_asr.py`、583 MB 模型已删。原因有两条：说话人分离在 CPU 小模型上不稳
> （片内阈值聚类仍会把同一人劈成两个），错字率也明显高于 paraformer-v2；留着它等于给一条
> "能用但不可信"的本地路。**能力矩阵里转写那一行没有「本机」可选**，只有云端。

要内网自建，仍然可以：起一个 funasr 兼容服务（自备 torch 环境或 funasr-server 包装），
把 `ONTO_CLOUD_BASE` 指向它——`cloud_asr.py` 的 funasr 分支一行不改就能接：

```bash
set ONTO_CLOUD_BASE=http://127.0.0.1:8000
set ONTO_CLOUD_PROVIDER=local-funasr
```

自检：

```bash
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/v1/audio/transcriptions \
     -F file=@sample.wav -F model=paraformer -F response_format=verbose_json
```

以下是被删掉的那套实现的实测与教训，留作对照——**不要照着它重建本地转写**，
它正是被判定"不可信"的那条路（16 核 CPU、300 s 片、16 kHz 单声道）：

| 环节 | 用时 | 折算 |
| --- | --- | --- |
| 识别（paraformer int8） | 18–20 s / 300 s 片 | **15–16× 实时** |
| 加标点（CT-transformer） | < 1 s / 片 | — |
| 说话人分离（pyannote+CAM++） | 33–37 s / 300 s 片 | 最慢的一环，约占总时长 2/3 |

两条与实现绑定的经验（对任何自建 ASR 都成立）：

1. **标点模型不能省**。B6 靠「？」认问句，没有标点等于把邀答数判成 0；paraformer 本身不出标点。
2. **片内不要固定 `num_clusters=2`**。一片 300 s 里常常只有一个人在说，硬聚成 2 簇会把同一个人
   劈成两个「说话人」，之后按累计时长判教师就会判反。阈值聚类 + 跨片锚点对齐能缓解，
   但缓解不等于可信——这也是本包最终撤掉本地转写的原因。

**阿里云百炼（dashscope）**

无需部署，但要准备一个服务端能下载的地址：

- 把 `data/derived/<asset_code>/asr_chunks/<hint>/` 映射到 OSS 或内网静态服务；
- 把该目录的 HTTP 前缀填进 `ONTO_ASR_FILE_BASE`（末尾不带斜杠）；
- 注意 DashScope 单次只收 1 个 URL，且 URL 里的中文/空格要 URL 编码（代码已 `quote`）。

### 步骤 1：配置

两种写法，**环境变量优先**：`set ONTO_CLOUD_KEY=sk-…` 临时生效；或者写进
`conf/cloud.local.json`（`{"base": …, "key": …, "asr_model": "paraformer-v2"}`，字段见
`docs/06` §7.2），不用每次开窗都设一遍。文件含明文密钥，`.gitignore` 已排除。

| 环境变量 | 说明 | 示例 |
| --- | --- | --- |
| `ONTO_CLOUD_BASE` | funasr 服务根地址；dashscope 填 `https://dashscope.aliyuncs.com` | `http://10.0.0.21:8000` |
| `ONTO_CLOUD_KEY` | funasr 无鉴权可留空；dashscope 必填 API Key | `sk-xxx` |
| `ONTO_CLOUD_PROVIDER` | 仅用于展示 | `funasr-gpu` |
| `ONTO_ASR_PROVIDER` | `funasr` / `dashscope`，留空按 base 猜 | `funasr` |
| `ONTO_ASR_MODEL` | funasr: `paraformer`；dashscope: `paraformer-v2` | `paraformer` |
| `ONTO_ASR_CHUNK_S` | 切片长度（秒），默认 300 | `300` |
| `ONTO_ASR_WHOLE` | `auto`（默认）/ `never` / `always`，见 §3.1 | `auto` |
| `ONTO_ASR_WHOLE_MAX_S` | 整段时长上限（秒），默认 43200（12 h） | `43200` |
| `ONTO_ASR_WHOLE_MAX_MB` | 整段体积上限（MB），默认 2048（2 GB） | `2048` |
| `ONTO_ASR_TIMEOUT` | 单片超时 / 轮询上限（秒），默认 180 | `180` |
| `ONTO_ASR_RETRY` | 单片失败重试次数，默认 2 | `2` |
| `ONTO_ASR_SPK` | 是否请求说话人分离，默认 `0`（关） | `0` |
| `ONTO_ASR_FILE_BASE` | **仅 dashscope**：切片目录的 HTTP 前缀；**留空则走官方临时上传** | `https://oss…/asr/` |
| `ONTO_ASR_UPLOAD` | `auto`（默认，有 FILE_BASE 用它、没有就临时上传）/ `filebase` / `policy` | `auto` |
| `ONTO_ASR_WHOLE_HARD_S` | dashscope 单段硬上限，默认 6600（paraformer-v2 官方限制） | `6600` |

`ONTO_CLOUD_BASE`/`KEY` 不配时，`/api/cloud/status` 报 `configured=false`，任务可以照常登记，
但**任何接口都不会发出请求**；点「发送」返回 409 `CLOUD_NOT_CONFIGURED`，任务状态不变。

#### 1.1 片怎么送到云端：两条路，别自己搭公网

| | 自有文件宿主（`ONTO_ASR_FILE_BASE`） | 官方临时上传（默认，`ONTO_ASR_UPLOAD=auto` 且 FILE_BASE 为空） |
| --- | --- | --- |
| 前提 | 把 `asr_chunks/<hint>/` 映射到 OSS 或内网静态服务 | 只要一个 API Key |
| 每片动作 | 直接把 `https://…/chunk_000.wav` 交给 `file_urls` | `getPolicy` → multipart 传到临时 OSS → 得到 `oss://…` |
| 额外请求头 | 无 | `X-DashScope-OssResourceResolve: enable`（少了会报「URL 不合法」） |
| 有效期 | 自己管 | 文件 48 h、凭证 300 s（每片现取现用） |
| 适用 | 长期跑、批量回灌 | 评审演示、本机没有公网存储 |

临时上传的单片上限由 `getPolicy` 返回的 `max_file_size_mb` 决定（300 s 的 16 kHz 单声道约 9.6 MB，
远低于上限），代码在超过时会直接拒绝而不是让服务端 413。**整段送还有一条硬限制**：
paraformer-v2 单段只吃 6600 s，`whole_allowed()` 里单列了一条判据——2 h 50 min 这种必须切片，
否则会白等一轮超时再退。

### 步骤 2：跑预处理，拿到 16 kHz 副本

界面：场次详情 → 预处理 → 跑全部（或至少 `probe` + `audio`）。
命令行等价：`POST /api/sessions/{sid}/assets/{aid}/preprocess {"steps":["probe","audio"]}`。

产物：`data/derived/<asset_code>/audio16k.wav`。上云清单里对应项转 `ok`。

### 步骤 3：建任务（双轨就建两条）

界面：场次详情 → 上云清单 → 「提交「课堂语音转写」」。
**场次有几路音视频就建几条任务**（前端已按资产逐个建），因为：

- 领夹轨 ≈ 只有教师，全向轨 ≈ 学员与环境（v3.0 §5.1(3) 的"物理先验"）；
- 两路混成一条，角色就只能靠说话人分离推断，DER 34%–45% 的误差会直接落到 B6「学生应答数」上。

接口：

```json
POST /api/cloud/tasks
{"session_id":"…","module":"asr","domain":"audio","asset_id":"<MediaAsset.id>"}
```

`asset_id` 可省，省了取第一份有 `audio16k.wav` 的资产——单轨场次够用，双轨必须显式给。

### 步骤 4：发送（这一步才真正联网）

界面：任务行右侧「发送」。命令行：

```
POST /api/cloud/tasks/{tid}/send
```

内部按顺序做：

1. 读 `payload.target_asset`（没有就取第一份带 `audio16k.wav` 的）；
2. **先判整段还是切片**（§3.1）：整段就把 `audio16k.wav` 硬链接成 `asr_chunks/<hint>/whole.wav` 一次送；
   整段失败或不允许整段，才切片到 `chunk_%03d.wav`，已存在且 >1 kB 就复用（**断点续跑**）；
3. 逐片请求，失败按 `ONTO_ASR_RETRY` 重试，退避 1.5s/3s；
4. 每片结果加 `t0` 偏移后合并，按 `(t0,t1)` 排序（整段结果**不加**偏移）；
5. 角色映射（见步骤 5），算时码覆盖率；
6. 走 `perception.transcript.ingest(source='asr_external', state='候选')` 落库；
7. 任务 `待上云 → 上云中 → 已回填`；任一步失败 → `失败` + `error` + `error_detail`（整段与逐片原因）。

**请求契约（funasr）**

```
POST {base}/v1/audio/transcriptions
Content-Type: multipart/form-data
  file=<whole.wav | chunk.wav>  model=paraformer  response_format=verbose_json  [spk=true]
```

**请求契约（dashscope）**

```
POST {base}/api/v1/services/audio/asr/transcription
Authorization: Bearer <KEY>
X-DashScope-Async: enable          ← 少这个头就提交不了
{"model":"paraformer-v2",
 "input":{"file_urls":["<FILE_BASE>/whole.wav"]},
 "parameters":{"channel_id":[0],"language_hints":["zh"],
               "disfluency_removal_enabled":false}}
→ {"output":{"task_id":"…"}}
GET {base}/api/v1/tasks/{task_id}   → output.task_status ∈ PENDING/RUNNING/SUCCEEDED/FAILED
                                    → output.results[0].transcription_url
GET <transcription_url>             → transcripts[].sentences[{begin_time,end_time,text,speaker_id}]（毫秒）
```

结果链接有有效期，所以下载必须紧跟在 `SUCCEEDED` 之后（代码里就是这么做的，不缓存 URL）。

### 步骤 5：归一化与角色映射

三种返回形状都要接住，按优先级：

| 来源 | 字段 | 处理 |
| --- | --- | --- |
| funasr verbose_json | `segments[]` / `sentence_info[]` | 直接用 `start/end/text/speaker` |
| funasr（AutoModel 风格） | `text` + `timestamp[]`（毫秒，与**去标点后的字**一一对应） | 逐字走串，遇 `。？！；` 收句，取首字起、末字止 |
| dashscope | `transcripts[].sentences[]` | `begin_time/end_time` 除以 1000 |

`text_only`（只有整段文本、无时间戳）**丢弃**并记 warning——没有时码的句子对 B1/B6 无用，
留着会让覆盖率虚高。

角色映射只做师生两级：

| 条件 | 结果 | `role_source` |
| --- | --- | --- |
| `MediaAsset.role = teacher_mic` | 整轨 teacher | `track` |
| `role = room_mic` 且同场次另有 `teacher_mic` | 整轨 student | `track` |
| `role = room_mic` 但**没有**领夹轨 | 不判，退回推断 | — |
| 文件名含「领夹/teacher/track0」等 | 按名字判 | `track` |
| 以上都没有，有说话人标签 | 累计时长最长者判 teacher | `inferred` |
| 以上都没有，无标签 | 全部 unknown | `none` |

**单轨全向麦不能整轨判学员**：教师也在里面说话，整轨判学生会把教师话语全部标错。
这种情况退回 `mix`，宁可用推断并标 `inferred`，也不给一个看起来很确定的错标签。

### 步骤 6：复核

候选转写不参与计分（`state=候选`）。到「证据与复核」页看句数与字数，点「核对通过」变
`已核对` 后才进 B1/B4/B6/C1 的计算。同一资产重复发送会先软删旧转写（`_supersede`），
不会把 Utterance 越滚越多。

---

## 五、验证方式

**端到端（不需要 GPU、不需要模型权重）**

```bash
set ONTO_MYSQL_DB=onto_smoke
python backend/tools/verify_asr_chain.py                        # 切片 + 字级时间戳聚句
python backend/tools/verify_asr_chain.py --fmt segments         # 切片 + segments 直通
python backend/tools/verify_asr_chain.py --mode whole           # 整段：只发 1 次、时码不加偏移
python backend/tools/verify_asr_chain.py --mode whole-fallback  # 整段 500 → 自动退回切片
```

它会起一个假 funasr-server（`backend/tools/mock_asr.py`，时间码按**真实音频时长**生成），
造 10 s wav、以「领夹-track0.wav」上传、跑预处理、建任务、发送，然后断言：

- 状态走到「已回填」，转写是**候选**；
- 切片：10 s / 4 s 一片 → 3 片，最后一片句子 `t0 ≥ 8`（偏移生效）；
- 整段：`chunks` 只有 1 条且 `mode=whole`，最大 `t0 < 9.9`（**没有**被二次偏移），聚出 2 句；
- 整段失败：整段那条带 `error` 留在 `chunks` 里，随后仍切了 3 片、偏移照样生效、`mode=chunked`；
- `role_source=track`（文件名「领夹」→ 整轨教师）；
- 转写挂在**上传的那个资产**上（没串到同场次其它资产）；
- 已回填任务再发送 → 409；
- 停掉服务后发送 → 任务「失败」，且逐片记录了「连不上」。

实测：四种组合（chunk / whole / whole-fallback / whole+segments）全部通过，每轮约 15 s。

它验证的是发送器与归一化，**不是识别精度**。精度只能在真实 Paraformer 上测：
用同一段人工转写音频跑 `funasr-server`，对比句数与字错率，再决定是否切 FireRedASR。

**dashscope 单验（只花钱、不建任务、不写库）**

```bash
set ONTO_CLOUD_KEY=sk-xxxxxxxx
python backend/tools/dashscope_check.py --policy-only     # 只验 Key 与上传凭证，0 花费
python backend/tools/dashscope_check.py                   # 切 20 s 真音频，走完整四步
```

它把「凭证 → 临时上传 → 提交（带 oss 解析头）→ 轮询 → 取回句子」逐段打点，
任何一段失败都能立刻看出是哪一段，不必等 35 片跑完才报错。20 s 音频约 ¥0.0016。

**实测记录（2026-12-08，真实课堂录音 2 h 50 min）**

| 项目 | 实测值 |
| --- | --- |
| 素材 | `培训资源/2/AI相关产业及华为转型分享.m4a`，10255.6 s，48 kHz 立体声，167 MB |
| 任务 | `CT-20261208095721-b9f75e`，`已回填`，发送 **310.5 s** |
| 请求 | 35 次（`ONTO_ASR_WHOLE=auto` 因 >6600 s 硬限而切片），**35/35 成功**，`audio.mode=chunked` |
| 归一化 | **1221 句 / 40341 字**，时码覆盖 **90.8%**（9312/10256 s），`role_source=diarization` |
| 角色 | teacher 1164 句 / student 57 句（spk0 按累计时长判教师，标 `inferred`，需复核） |
| 计分 | `C_w=0.22 / P=10.1`：B1 271.28 字/分 → 73.4；B6 x=0.064 → 6.4；其余 5 项缺人工量 |
| 费用 | 约 ¥0.82（0.00008 元/秒 × 10255 s） |

顺带修掉一个取数 bug：B1 原来「句子只要和 30 s 窗有重叠就把整句字数记进这个窗」，跨窗句子被记两次，
2 h 50 min 录音被抬到 345.63 字/分（p90 462）；改成按重叠比例摊字后 271.28 字/分（p90 315.3）。

**边界（不联网）**

```bash
ONTO_MYSQL_DB=onto_smoke python backend/tests/smoke.py --spawn
# cloud_send_guard：未配置时 409 + 状态不变；sender 字段报告 asr 已接入
```

---

## 六、已知限制

1. **dashscope 已真跑通，但只跑过 paraformer-v2**。2026-12-08 用真实 Key 跑 2 h 50 min 课堂录音：
   35 片全成功、310.5 s、1221 句、覆盖率 90.8%（明细见 §五「实测记录」）。**打包版 `funasr-server`
   的 `verbose_json` 仍未核**——字段形状对齐的是 funasr 的公开契约，不是那个包的实现。
   自建服务需自己准备（本包已不含本机转写引擎，见步骤 4）。
2. **自建服务的内存边界要看清**。300 s 片（9.6 MB）很稳；**整段 313 MB 走 multipart 会卡死**：
   发送侧要把整个文件读进内存再拼 multipart（约 626 MB），服务侧还要 split 出副本，
   本机只剩 1.4 GB 可用内存时实测 4 分钟无响应。所以自建一律切片（`ONTO_ASR_WHOLE=never`），
   整段优先只对 dashscope 有意义。
3. **说话人分离默认关**。开 `ONTO_ASR_SPK=1` 需要服务端有 CAM++ 权重，且 dashscope 仅支持单声道；
   单轨场次开了也只能得到匿名 `spk0/spk1`，仍要人确认谁是教师。
4. **切片不跨片合并句子**。片边界正好切断一句话时，会出现两个短句；时码不错，只是碎。
   300 s 一片时这种情况很少，没有做后处理。云端整段模式（§3.1）从根上避免了这个问题；
   自建 funasr 仍是切片，接缝处的碎句要在复核时看一眼。
5. **不做文本脱敏**。转写落库是原文；`embedding`/`llm_score` 要出校时才需要 NER 替换
   （清单里「机构脱敏规则」目前是 `warn`）。
6. **异步不足**。发送是同步 HTTP 请求：实测 2 h 50 min 录音、35 片、**310.5 s** 才返回。
   请求期间界面上的任务停在「上云中」，浏览器切走再回来刷新即可（状态与结果都落盘，客户端断开不影响
   服务端跑完）；但没有后台队列与进度条——这是刻意的：要上队列就得连状态机一起做，等确认长期使用再动。

---

## 六.5 检查点召回（embedding）：只送文本，只做候选排序

转写解决「说了什么」，但 A 的覆盖维度 V 还要回答「说的内容覆盖了哪条检查点」。
这一段由 `services/cloud_embedding.py` 做，边界只有一句：**它排序，人判定**。

### 送什么

| 项 | 内容 |
| --- | --- |
| 语料端 | 已核对转写里的**教师**话轮，并按约 220 字并块（1164 句 → 227 块） |
| 目标端 | 每个检查点的判据文本（前面拼上目标文本做语境） |
| 不送 | 音频、原片、学员话轮、候选转写、任何个人标识 |

载荷里会先把已核对转写导成 `data/derived/<asset>/transcript.json`（每家每次都重写，
避免把上一版文本送出去），再把它作为 `transcript.json` 工件挂进 `inputs`；
检查点判据在 `extra.targets`。**载荷就是发出去的全部文本**，复核时照着它回看即可。

### 两条后端

| | dashscope `text-embedding-v3` | 自建 BGE-M3 / bge-small-zh |
| --- | --- | --- |
| 地址 | `ONTO_CLOUD_BASE=https://dashscope.aliyuncs.com` | `ONTO_EMBED_BASE=http://内网:8080` |
| 密钥 | `ONTO_CLOUD_KEY` 必有 | 可无（自建常不鉴权） |
| 接口 | `POST /api/v1/services/embeddings/text-embedding/text-embedding` | `POST {base}/v1/embeddings`（OpenAI 兼容） |
| 单请求上限 | **10 条**（多了直接 400 `batch size is invalid`） | 16 条 |
| 维度 | 1024（返回已归一化） | BGE-M3 1024 |

### 实测（2026-12-08，S-2026-1202，2 h 50 min 课堂）

| 项目 | 值 |
| --- | --- |
| 规模 | 教师话轮 1164 句 → 227 块；检查点 2 个 |
| 耗时 | **11.8 s**（117 次请求，10 条/次） |
| tokens | 28 309 |
| 费用 | 约 **¥0.02**（text-embedding-v3 按量计费） |
| 结果 | 每个检查点前 5 句，带时码与余弦；例：判据「讲清算力/模型/应用三层」的 top1 是 0.62 的那句「……最重要的第一个指标就是人均的算力……」 |

### 三条不能越的线

1. **不写库**。结果只在任务 JSON（`result.body`），`applied.written_to_db=false`。
   写进 `InputValue` 就等于让余弦冒充 `c_jk`，A 的 V 会变成模型定的。
2. **不设阈值**。没有「相似度 > 0.6 就算覆盖」这种规则——分数只排序，判读看句子本身。
3. **只读已核对转写**。候选里的错字会被当成「教师原话」拿去比对，等于拿识别误差当证据。

界面上这块挂在 A 卡底部（「检查点召回候选」），一行一句带时码，`跑召回` 会先报
「要送多少条、去哪家、约多少钱」再发。

## 七、与 v3.0 口径的对应

| v3.0 结论 | 落点 |
| --- | --- |
| 只上派生数据，原片不出校 | `build_payload` 只收 `audio16k.wav`；`send_task` 只认这一个文件；manifest blocked 直接拒绝构造 |
| 48k 原档留本地做基频/韵律 | `audio_analysis.json` 的 F0 来自原档，不上云 |
| 只承诺师生二分类 | `assign_roles` 只有 teacher/student/unknown 三值，不细分到学员个人 |
| 双轨提供物理角色先验 | `_hint_of` 按 `role` 判，room_mic 需有领夹轨才判学员 |
| Paraformer 字级时间戳是刚需 | `sentences_from_timestamp` 聚句，不引强制对齐 |
| 转写与音频共享误差，不作独立证据 | 结果固定 `state=候选`，复核后才计分；`lineage` 写在载荷里 |
| 云不可用照常出本地指标 | 失败只影响转写相关指标，其余照算，缺的显示为空 |
